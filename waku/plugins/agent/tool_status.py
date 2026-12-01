"""Toolset wrapper that reports tool activity to the chat.

Tracing the tool call at the toolset level means every tool is covered — the
sandbox, the file reader, search, image generation, MCP tools — without each
tool having to know it is being reported, and without duplicating the agent's
existing per-node logging.

Failing to report is never allowed to fail the tool: a Telegram error while
editing the status message is swallowed and the tool result still returns.
"""

from __future__ import annotations

from typing import Any

from pydantic_ai.toolsets import WrapperToolset
from pydantic_ai.toolsets.abstract import AgentDepsT, ToolsetTool

from waku.logger import logger

from . import status


class StatusReportingToolset(WrapperToolset[AgentDepsT]):
    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: Any,
        tool: ToolsetTool[AgentDepsT],
    ) -> Any:
        deps = getattr(ctx, "deps", None)
        if deps is None:
            return await super().call_tool(name, tool_args, ctx, tool)
        try:
            await status.notify_tool_start(deps, name, tool_args)
        except Exception as e:
            logger.debug(f"Tool status start failed for {name}: {e}")
        try:
            return await super().call_tool(name, tool_args, ctx, tool)
        finally:
            try:
                await status.notify_tool_end(deps, name, tool_args)
            except Exception as e:
                logger.debug(f"Tool status end failed for {name}: {e}")


__all__ = ["StatusReportingToolset"]
