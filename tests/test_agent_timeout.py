import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.enums import ChatAction

from kmua.config import app_config
from kmua.plugins.agent import runner, status
from kmua.plugins.agent.output import StreamingOutput, TypingKeepAlive


@pytest.mark.asyncio
async def test_agent_run_timeout_cancels_turn_and_notifies_user(monkeypatch):
    cancelled = asyncio.Event()

    async def stuck_agent_run(**_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(runner, "_run_agent_impl", stuck_agent_run)
    monkeypatch.setattr(app_config, "agent_run_timeout", 0.01)
    message = SimpleNamespace(reply_text=AsyncMock())

    await runner.run_agent(
        agi=None,
        client=AsyncMock(),
        message=message,
        user_id=123,
        chat_id=456,
        user_prompt=[],
        history=[],
        deps=SimpleNamespace(is_guest_mode=False),
        multimodal_model=None,
        model=None,
        lang="vi-VN",
    )

    assert cancelled.is_set()
    message.reply_text.assert_awaited_once()
    assert "quá nhiều thời gian" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_owner", [True, False])
async def test_user_without_deadline_can_stop_their_own_turn(monkeypatch, is_owner):
    user_id, chat_id = 101, -200
    requester = SimpleNamespace(id=user_id, is_bot=False)
    message = SimpleNamespace(reply_text=AsyncMock(), sender_chat=None, from_user=requester)
    client = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(id=7)),
        delete_messages=AsyncMock(),
    )
    deps = SimpleNamespace(
        is_guest_mode=False, callback_user=None, message=message,
        chat_id=chat_id, user_id=user_id, client=client,
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def work(**_kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def unexpected_deadline(*_args, **_kwargs):
        pytest.fail("A turn should not use wait_for when the deadline is disabled")

    monkeypatch.setattr(app_config, "owners", [user_id] if is_owner else [])
    monkeypatch.setattr(app_config, "agent_run_timeout", 0)
    monkeypatch.setattr(app_config, "agent_user_cooldown_seconds", 0)
    monkeypatch.setattr(runner, "_run_agent_impl", work)
    monkeypatch.setattr(runner.asyncio, "wait_for", unexpected_deadline)
    request = asyncio.create_task(runner.run_agent(
        None, client, message, user_id, chat_id, [], [], deps, None, None, "vi-VN",
    ))
    async with asyncio.timeout(2):
        await started.wait()
        keyboard = client.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        button = keyboard[0][0]
        assert "Dừng tác vụ" in button.text
        query = SimpleNamespace(
            data=button.callback_data, answer=AsyncMock(),
            from_user=SimpleNamespace(id=999, is_bot=False),
            message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
        )
        await status.stop_turn_callback(client, query)
        assert query.answer.await_args.kwargs["show_alert"]
        assert not cancelled.is_set()
        query.from_user = requester
        await status.stop_turn_callback(client, query)
        await request

    assert cancelled.is_set()
    assert deps.stop_turn_token is None
    assert button.callback_data.split(":")[1] not in status.active_turns
    client.delete_messages.assert_awaited_once_with(chat_id, 7)
    assert "Đã dừng" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_typing_keep_alive_sends_cancel_when_stopped():
    client = SimpleNamespace(send_chat_action=AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=456))
    typing = TypingKeepAlive(client, message)

    typing.start()
    await asyncio.sleep(0)
    await typing.stop()

    actions = [call.kwargs["action"] for call in client.send_chat_action.await_args_list]
    assert ChatAction.TYPING in actions
    assert actions[-1] == ChatAction.CANCEL


@pytest.mark.asyncio
async def test_streaming_abort_stops_official_draft_task():
    message = SimpleNamespace(
        chat=None,
        sender_chat=None,
        from_user=None,
        guest_query_id=None,
    )
    output = StreamingOutput(AsyncMock(), message)
    output.official_draft.stop = AsyncMock()

    await output.abort()

    output.official_draft.stop.assert_awaited_once()
