import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pyrogram.types import InlineKeyboardMarkup

from kmua.config import app_config
from kmua.plugins.agent.tools import ask


CHAT_ID = -100123456
USER_ID = 5523842976


def _message(message_id):
    return SimpleNamespace(
        id=message_id, chat=SimpleNamespace(id=CHAT_ID),
        from_user=SimpleNamespace(id=98765, is_bot=True), sender_chat=None,
        reply_markup=None,
    )


def _query(message, index=0, user_id=USER_ID):
    return SimpleNamespace(
        message=message, from_user=SimpleNamespace(id=user_id, is_bot=False),
        data=f"agentask:{CHAT_ID}:{USER_ID}:{index}", answer=AsyncMock(),
    )


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(app_config, "agent", True)
    monkeypatch.setattr(ask, "is_chat_allowed", lambda _id: True)
    callback = ask._run_agent_for_ask
    yield
    ask.set_run_callback(callback)


@pytest.mark.asyncio
async def test_inline_tool_is_exposed_and_sends_keyboard():
    from pydantic_ai import Agent, Tool
    agent = Agent(tools=[Tool(ask.send_inline_buttons)])
    assert "send_inline_buttons" in agent._function_toolset.tools
    assert agent._output_toolset is None

    sent = _message(111)
    client = SimpleNamespace(send_message=AsyncMock(return_value=sent))
    ctx = SimpleNamespace(deps=SimpleNamespace(
        user_id=USER_ID, chat_id=CHAT_ID, message=_message(99), client=client,
    ))
    try:
        result = await ask.send_inline_buttons(ctx, "Chọn màu?", ["Đỏ", "Xanh"])
        assert "Đã gửi" in result
        kwargs = client.send_message.await_args.kwargs
        assert kwargs["chat_id"] == CHAT_ID
        assert isinstance(kwargs["reply_markup"], InlineKeyboardMarkup)
        assert [row[0].text for row in kwargs["reply_markup"].inline_keyboard] == ["Đỏ", "Xanh"]
        assert [row[0].callback_data for row in kwargs["reply_markup"].inline_keyboard] == [
            f"agentask:{CHAT_ID}:{USER_ID}:0", f"agentask:{CHAT_ID}:{USER_ID}:1",
        ]
        state = await ask.get_ask_state(CHAT_ID, USER_ID)
        assert state.message_id == 111
    finally:
        await ask.clear_ask_state(CHAT_ID, USER_ID)


@pytest.mark.asyncio
async def test_inline_callback_requires_current_bot_message_and_consumes_once():
    sent = _message(222)
    sent.reply_markup = InlineKeyboardMarkup([])
    callback = AsyncMock()
    ask.set_run_callback(callback)
    with patch.object(ask.database, "get_user_by_id", AsyncMock(return_value=object())):
        await ask.memstore.set(ask._state_key(CHAT_ID, USER_ID), ask.AskState(
            options=["Đỏ", "Xanh"], question="Chọn màu?",
            message_id=222, created_at=time.monotonic(),
        ))
        try:
            client = SimpleNamespace(edit_message_reply_markup=AsyncMock())
            wrong_message = _query(_message(221))
            await ask._on_ask_answer(client, wrong_message)
            assert await ask.get_ask_state(CHAT_ID, USER_ID) is not None
            wrong_chat = _message(222)
            wrong_chat.chat.id = CHAT_ID - 1
            await ask._on_ask_answer(client, _query(wrong_chat))
            assert await ask.get_ask_state(CHAT_ID, USER_ID) is not None
            wrong_sender = _message(222)
            wrong_sender.from_user.is_bot = False
            await ask._on_ask_answer(client, _query(wrong_sender))
            assert await ask.get_ask_state(CHAT_ID, USER_ID) is not None
            other_user = _query(sent, user_id=123)
            await ask._on_ask_answer(client, other_user)
            assert await ask.get_ask_state(CHAT_ID, USER_ID) is not None
            callback.assert_not_awaited()

            selected = _query(sent, index=1)
            await ask._on_ask_answer(client, selected)
            callback.assert_awaited_once()
            assert callback.await_args.kwargs["caller"] is selected.from_user
            assert "Xanh" in callback.await_args.kwargs["user_prompt"]
            assert await ask.get_ask_state(CHAT_ID, USER_ID) is None
            await ask._on_ask_answer(client, selected)
            assert callback.await_count == 1
        finally:
            await ask.clear_ask_state(CHAT_ID, USER_ID)


@pytest.mark.asyncio
async def test_inline_callback_rejects_expired_question():
    message = _message(333)
    await ask.memstore.set(ask._state_key(CHAT_ID, USER_ID), ask.AskState(
        options=["Đỏ", "Xanh"], question="Chọn màu?", message_id=333,
        created_at=time.monotonic() - ask._ASK_TTL_SECONDS - 1,
    ))
    try:
        query = _query(message)
        await ask._on_ask_answer(SimpleNamespace(), query)
        query.answer.assert_awaited_once()
        assert await ask.get_ask_state(CHAT_ID, USER_ID) is not None
    finally:
        await ask.clear_ask_state(CHAT_ID, USER_ID)
