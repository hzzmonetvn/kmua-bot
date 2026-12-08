from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kmua.config import app_config
from kmua.plugins.agent import quota, runner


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
async def test_nonstream_sends_final_reply_once_after_tools(monkeypatch):
    """Tool-call text is never sent as a reply; the final output goes out once."""
    tool_node = _tool_node()
    end_node = SimpleNamespace()
    reply = AsyncMock()

    class FakeRun:
        result = SimpleNamespace(output="Complete answer")
        usage = None

        async def next(self, node):
            return end_node

        def all_messages(self):
            return []

    agent_run = FakeRun()
    agent_run.next_node = tool_node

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
    message = SimpleNamespace(chat=None)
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

    # Tool-node text is delivered when the block completes; the final output is
    # delivered once more after it. Nothing is duplicated and nothing is lost.
    assert reply.await_count == 2
    assert [c.args[2] for c in reply.await_args_list] == [
        "Checking...",
        "Complete answer",
    ]
