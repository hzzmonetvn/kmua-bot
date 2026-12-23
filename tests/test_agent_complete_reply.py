from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage

from kmua.config import app_config
from kmua.plugins.agent import quota, runner, turn_tokens


def _tool_node(text="Checking...", tool_name="lookup"):
    return SimpleNamespace(
        model_response=SimpleNamespace(
            usage=RequestUsage(output_tokens=65),
            parts=[
                SimpleNamespace(part_kind="text", content=text),
                SimpleNamespace(part_kind="tool-call", tool_name=tool_name),
            ]
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["final", "duplicate", "tool_only", "silent"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_reports_turn_total_once(monkeypatch, mode, streaming):
    tool_node = _tool_node()
    end_node = SimpleNamespace()
    reply = AsyncMock()
    clock = 0.0
    monkeypatch.setattr(turn_tokens, "monotonic", lambda: clock)

    @asynccontextmanager
    async def stream(_):
        async def events():
            nonlocal clock
            clock = 0.1
            yield PartStartEvent(index=0, part=ThinkingPart("Reasoning"))
            clock = 0.2
            yield PartStartEvent(index=1, part=TextPart(" "))
            if mode != "tool_only":
                clock = 0.5
                yield PartDeltaEvent(index=1, delta=TextPartDelta("Checking..."))
        yield events()

    request_node = SimpleNamespace(stream=stream)

    class FakeRun:
        usage = RunUsage(input_tokens=1050, output_tokens=65, requests=2)

        ctx = object()

        async def next(self, node):
            nonlocal clock
            if node is request_node:
                clock = 2.0
                return tool_node
            clock = 4.0
            turn_tokens.record(RunUsage(requests=1, input_tokens=100, output_tokens=15))
            if mode == "tool_only":
                turn_tokens.mark_content_sent()
            return end_node

        def all_messages(self):
            return []

    agent_run = FakeRun()
    agent_run.next_node = end_node if mode == "silent" else request_node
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

    monkeypatch.setattr(app_config, "agent_streaming", streaming)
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
            is_model_request_node=lambda node: node is request_node,
            is_end_node=lambda node: node is end_node,
        ),
    )

    client = MagicMock()
    message = SimpleNamespace(chat=None, reply_text=AsyncMock())
    with turn_tokens.collect(RunUsage(requests=1, input_tokens=50, output_tokens=10)):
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

    ttfs = "0.50s" if streaming and mode != "tool_only" else "N/A"
    footer = f"Token: Input 1,200 · Output 90 · 32.5 toks/s · TTFS: {ttfs} · Requests: 4 · Time: 4.00s"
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


@pytest.mark.asyncio
async def test_streaming_business_reply_is_delivered_once_with_ttfs(monkeypatch):
    from kmua.plugins import business_chat

    clock = 0.0
    monkeypatch.setattr(turn_tokens, "monotonic", lambda: clock)
    reply = AsyncMock()

    async def stream(_messages, _info):
        nonlocal clock
        clock = 0.25
        yield "Hello"
        reply.assert_not_awaited()
        clock = 1.5
        yield " there."

    monkeypatch.setattr(app_config, "business_chat_enabled", True)
    monkeypatch.setattr(app_config, "agent_streaming", True)
    monkeypatch.setattr(business_chat, "_should_reply", lambda _: True)
    monkeypatch.setattr(business_chat, "_connection_permissions", {"test": (True, None)})
    monkeypatch.setattr(business_chat, "_make_business_agent", lambda: Agent(FunctionModel(stream_function=stream)))
    monkeypatch.setattr(business_chat, "reply_output", reply)
    monkeypatch.setattr(business_chat.memttlcache, "get", AsyncMock(return_value=[]))
    monkeypatch.setattr(business_chat.memttlcache, "set", AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1234), business_connection_id="test",
        text="hello", from_user=None,
    )

    await business_chat._reply_to_business_message(MagicMock(), message)

    reply.assert_awaited_once()
    text = reply.await_args.args[2]
    assert text.startswith("Hello there.\n\nToken: Input ")
    assert text.endswith("toks/s · TTFS: 0.25s · Requests: 1 · Time: 1.50s")
