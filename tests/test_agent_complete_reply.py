from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai.usage import RunUsage

from kmua.config import app_config
from kmua.plugins.agent import quota, runner, turn_tokens


def _tool_node(text="Checking...", tool_name="lookup"):
    return SimpleNamespace(
        model_response=SimpleNamespace(
            parts=[
                SimpleNamespace(part_kind="text", content=text),
                SimpleNamespace(part_kind="tool-call", tool_name=tool_name),
            ]
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["final", "duplicate", "tool_only", "silent"])
async def test_nonstream_reports_turn_total_once(monkeypatch, mode):
    tool_node = _tool_node()
    end_node = SimpleNamespace()
    reply = AsyncMock()

    class FakeRun:
        usage = RunUsage(input_tokens=1050, output_tokens=65, requests=2)

        async def next(self, node):
            turn_tokens.record(RunUsage(input_tokens=100, output_tokens=15))
            if mode == "tool_only":
                turn_tokens.mark_content_sent()
            return end_node

        def all_messages(self):
            return []

    agent_run = FakeRun()
    agent_run.next_node = end_node if mode == "silent" else tool_node
    if mode == "tool_only":
        tool_node.model_response.parts = tool_node.model_response.parts[1:]
    agent_run.result = SimpleNamespace(output={
        "final": "Complete answer",
        "duplicate": "Checking...",
        "tool_only": runner.EndTurn(reason="Tool already sent content"),
        "silent": runner.EndTurn(reason="No reply needed"),
    }[mode])

    @asynccontextmanager
    async def fake_iter(agi, **_):
        yield agent_run

    monkeypatch.setattr(app_config, "agent_streaming", False)
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _: True)
    monkeypatch.setattr(runner, "get_chat_model_override", AsyncMock(return_value=None))
    monkeypatch.setattr(runner, "check_needs_multimodal", lambda *_: False)
    monkeypatch.setattr(runner, "_iter_with_spill_session", fake_iter)
    monkeypatch.setattr(runner, "TypingKeepAlive", lambda *_: AsyncMock())
    monkeypatch.setattr(runner, "reply_output", reply)
    monkeypatch.setattr(runner.memttlcache, "set", AsyncMock())
    monkeypatch.setattr(quota, "settle", AsyncMock())
    monkeypatch.setattr(
        runner,
        "Agent",
        SimpleNamespace(
            is_call_tools_node=lambda node: node is tool_node,
            is_model_request_node=lambda node: False,
            is_end_node=lambda node: node is end_node,
        ),
    )

    client = MagicMock()
    message = SimpleNamespace(chat=None, reply_text=AsyncMock())
    with turn_tokens.collect(RunUsage(input_tokens=50, output_tokens=10)):
        await runner._run_agent_impl(
            MagicMock(),
            client,
            message,
            123,
            -100123,
            ["hello"],
            [],
            SimpleNamespace(is_guest_mode=False),
            None,
            MagicMock(model_name="model"),
            "vi-VN",
            quota.Subject(user_id=123, chat_id=-100123, in_group=True),
        )

    footer = "Token: Input 1,200 · Output 90"
    sent = [c.args[2] for c in reply.await_args_list]
    if mode == "final":
        assert sent == ["Checking...", f"Complete answer\n\n{footer}"]
    elif mode == "duplicate":
        assert sent == ["Checking..."]
    else:
        assert not sent
    if mode in ("duplicate", "tool_only"):
        message.reply_text.assert_awaited_once_with(footer)
    else:
        message.reply_text.assert_not_awaited()
    assert turn_tokens.footer(None) == "Token: Input 0 · Output 0"
