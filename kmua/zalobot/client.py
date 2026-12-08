from __future__ import annotations

import asyncio
from typing import Any

from kmua.logger import logger

from . import state
from .handlers import handle_zalo_message
from .zlapi.Async import ZaloAPI
from .zlapi.models import ThreadType


class WakuZaloClient(ZaloAPI):
    def __init__(
        self,
        imei: str,
        session_cookies: dict[str, str],
        user_agent: str | None = None,
    ):
        super().__init__(
            phone="",
            password="",
            imei=imei,
            session_cookies=session_cookies,
            user_agent=user_agent,
            auto_login=False,
        )

    async def onListening(self) -> None:
        logger.success(f"Zalo bot connected and listening on WebSocket (uid={getattr(self, 'uid', 'unknown')})")

    async def _safe_handle_message(
        self,
        mid: Any,
        author_id: Any,
        message: Any,
        message_object: Any,
        thread_id: Any,
        thread_type: ThreadType,
    ) -> None:
        try:
            await handle_zalo_message(
                client=self,
                mid=mid,
                author_id=author_id,
                message=message,
                message_object=message_object,
                thread_id=thread_id,
                thread_type=thread_type,
            )
        except Exception as e:
            logger.error(f"Unhandled error in Zalo message handler: {e}")

    async def onMessage(
        self,
        mid: Any = None,
        author_id: Any = None,
        message: Any = None,
        message_object: Any = None,
        thread_id: Any = None,
        thread_type: ThreadType = ThreadType.USER,
    ) -> None:
        # Spawn message processing as tracked background task so WebSocket loop is not blocked by LLM calls
        task = asyncio.create_task(
            self._safe_handle_message(
                mid=mid,
                author_id=author_id,
                message=message,
                message_object=message_object,
                thread_id=thread_id,
                thread_type=thread_type,
            )
        )
        state.zalo_message_tasks.add(task)
        task.add_done_callback(state.zalo_message_tasks.discard)

    async def onEvent(self, event_data: Any, event_type: Any) -> None:
        logger.debug(f"Zalo event received ({event_type}): {event_data}")
