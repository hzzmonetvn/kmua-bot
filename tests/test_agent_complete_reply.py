from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kmua.config import app_config
from kmua.plugins.agent import runner


@pytest.mark.asyncio
@pytest.mark.parametrize("guest", [False, True])
async def test_nonstream_sends_final_reply_once_after_tools(monkeypatch, guest):
    tool_node = SimpleNamespace(model_response=SimpleNamespace(parts=[
        SimpleNamespace(part_kind="text", content="Checking..."),
        SimpleNamespace(part_kind="tool-call", tool_name="lookup"),
    ]))
    end_node = SimpleNamespace()
    reply = AsyncMock()

    class Run:
        result = SimpleNamespace(output="Complete answer")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def __aiter__(self):
            yield tool_node
            reply.assert_not_awaited()
            yield end_node

        def all_messages(self):
            return []

    agent = MagicMock()
    agent.iter.return_value = Run()
    monkeypatch.setattr(app_config, "agent_streaming", False)
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _: True)
    monkeypatch.setattr(runner, "get_chat_model_override", AsyncMock(return_value=None))
    monkeypatch.setattr(runner, "get_chat_effort_override", AsyncMock(return_value=None))
    monkeypatch.setattr(runner, "TypingKeepAlive", lambda *_: AsyncMock())
    monkeypatch.setattr(runner, "reply_output", reply)
    monkeypatch.setattr(runner.memttlcache, "set", AsyncMock())
    monkeypatch.setattr(runner, "Agent", SimpleNamespace(
        is_call_tools_node=lambda node: node is tool_node,
        is_model_request_node=lambda node: False,
        is_end_node=lambda node: node is end_node,
    ))
    client = MagicMock()
    message = SimpleNamespace(chat=None)
    deps = SimpleNamespace(is_guest_mode=guest)
    await runner._run_agent_impl(
        agent, client, message, 123, -100123, ["hello"], [], deps,
        None, "model", "vi-VN",
    )
    reply.assert_awaited_once_with(client, message, "Complete answer", deps=deps)
