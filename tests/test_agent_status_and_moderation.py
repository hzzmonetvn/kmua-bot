import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kmua.plugins.agent import datatype, status, tools
from kmua.plugins.agent.tools import prepare


def _deps(chat_id=-100123, guest=False):
    message = MagicMock()
    message.id = 10
    message.guest_query_id = "q" if guest else None
    deps = datatype.ContextDeps(
        client=MagicMock(send_message=AsyncMock(), edit_message_text=AsyncMock()),
        user_id=1,
        chat_id=chat_id,
        message=message,
    )
    return deps


@pytest.mark.asyncio
async def test_tool_start_sends_one_status_message_with_stop_button():
    deps = _deps()
    deps.stop_turn_token = "a" * 24
    sent = SimpleNamespace(id=99)
    deps.client.send_message.return_value = sent

    await status.notify_tool_start(deps, "sandbox_exec", {"command": "uname -a"})

    deps.client.send_message.assert_awaited_once()
    args, kwargs = deps.client.send_message.await_args
    assert args[0] == deps.chat_id
    assert "uname -a" in args[1]
    assert deps.status_message_id == 99
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data.startswith("agent_stop:")


@pytest.mark.asyncio
async def test_tool_end_edits_same_message_and_is_throttled(monkeypatch):
    deps = _deps()
    deps.stop_turn_token = "a" * 24
    deps.client.send_message.return_value = SimpleNamespace(id=99)
    clock = {"now": 1000.0}
    monkeypatch.setattr(status.time, "monotonic", lambda: clock["now"])

    await status.notify_tool_start(deps, "websearch", {"query": "x"})
    # The first edit after the initial send goes through.
    await status.notify_tool_end(deps, "websearch", {"query": "x"})
    deps.client.edit_message_text.assert_awaited_once()
    assert deps.client.edit_message_text.await_args.kwargs["message_id"] == 99

    # A second edit inside the throttle window is dropped.
    await status.notify_tool_end(deps, "websearch", {"query": "x"})
    assert deps.client.edit_message_text.await_count == 1

    clock["now"] += status._EDIT_INTERVAL_SECONDS + 1
    await status.notify_tool_end(deps, "websearch", {"query": "x"})
    assert deps.client.edit_message_text.await_count == 2


@pytest.mark.asyncio
async def test_guest_mode_never_posts_status():
    deps = _deps(guest=True)
    await status.show_turn_start(deps)
    await status.notify_tool_start(deps, "websearch", {"query": "x"})
    deps.client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_callback_only_accepts_the_requesting_user():
    task = MagicMock()
    task.done.return_value = False
    token, turn = status.track_turn(-100123, 42, task)
    try:
        other = SimpleNamespace(
            data=f"agent_stop:{token}",
            from_user=SimpleNamespace(id=43, is_bot=False),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123)),
            answer=AsyncMock(),
        )
        await status.stop_turn_callback(None, other)
        task.cancel.assert_not_called()
        assert turn.stop_requested is False

        owner = SimpleNamespace(
            data=f"agent_stop:{token}",
            from_user=SimpleNamespace(id=42, is_bot=False),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123)),
            answer=AsyncMock(),
        )
        await status.stop_turn_callback(None, owner)
        task.cancel.assert_called_once()
        assert turn.stop_requested is True
    finally:
        status.active_turns.pop(token, None)


@pytest.mark.asyncio
async def test_moderation_tools_are_gated_per_group(monkeypatch):
    tool_def = object()

    private_deps = _deps(chat_id=1234)
    ctx_private = SimpleNamespace(deps=private_deps)
    assert (
        await prepare.prepare_group_moderation_tools(ctx_private, tool_def) is None
    )

    group_deps = _deps(chat_id=-100123)
    ctx_group = SimpleNamespace(deps=group_deps)

    async def config_for(enabled):
        return SimpleNamespace(agent_group_manage_enabled=enabled)

    async def disabled(_cid):
        return await config_for(False)

    async def enabled(_cid):
        return await config_for(True)

    monkeypatch.setattr(prepare.database, "get_chat_config", disabled)
    assert await prepare.prepare_group_moderation_tools(ctx_group, tool_def) is None

    monkeypatch.setattr(prepare.database, "get_chat_config", enabled)
    assert (
        await prepare.prepare_group_moderation_tools(ctx_group, tool_def) is tool_def
    )


def test_moderation_functions_exist_for_registration():
    for name in (
        "ban_user",
        "mute_user",
        "promote_user",
        "lock_chat",
        "set_chat_title",
        "get_group_member_info",
    ):
        assert callable(getattr(tools, name))


def test_provider_keeps_prefixed_spec_when_flagged(monkeypatch):
    """A gateway that routes by 'cx/model' must receive the spec verbatim."""
    from kmua.plugins.agent import provider

    calls = {}

    class FakeModel:
        def __init__(self, model_name=None, provider=None, **kw):
            calls["model_name"] = model_name

    monkeypatch.setattr(provider, "VideoCapableOpenAIChatModel", FakeModel)
    monkeypatch.setattr(provider, "_make_openai_provider", lambda _n: object())
    monkeypatch.setattr(
        provider,
        "_get_provider",
        lambda _n: SimpleNamespace(type="chat_completions", keep_spec_as_model=True),
    )
    provider.make_chat_model("cx/codex-auto-review")
    assert calls["model_name"] == "cx/codex-auto-review"

    monkeypatch.setattr(
        provider,
        "_get_provider",
        lambda _n: SimpleNamespace(type="chat_completions", keep_spec_as_model=False),
    )
    provider.make_chat_model("cx/codex-auto-review")
    assert calls["model_name"] == "codex-auto-review"
