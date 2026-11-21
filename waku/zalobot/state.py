from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic_ai import Agent

    from .client import WakuZaloClient
    from .models import ZaloContextDeps

zalo_client: WakuZaloClient | None = None
zalo_task: asyncio.Task[None] | None = None
zalo_agent: Agent[ZaloContextDeps, str] | None = None
zalo_lock: asyncio.Lock = asyncio.Lock()
zalo_message_tasks: set[asyncio.Task[Any]] = set()


def runtime_status() -> str:
    if zalo_task is None:
        return "stopped"
    if zalo_task.done():
        try:
            exc = zalo_task.exception()
            return f"error: {exc}" if exc else "stopped"
        except (asyncio.CancelledError, Exception) as e:
            return f"stopped ({e})"
    if zalo_client is not None and getattr(zalo_client, "_listening", False):
        return "running"
    return "starting"
