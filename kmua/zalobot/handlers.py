from __future__ import annotations

import asyncio
from typing import Any

from kmua.config import app_config
from kmua.logger import logger

from . import state
from .models import ZaloContextDeps
from .zlapi.models import Message, ThreadType


def _matches_zalo_keyword(content: str) -> bool:
    content_lower = content.lower()
    keywords = app_config.zalo_keywords or app_config.bot_keywords
    if not keywords:
        return True
    return any(kw.lower() in content_lower for kw in keywords)


async def handle_zalo_message(
    client: Any,
    mid: str | int | None,
    author_id: str | int,
    message: str | None,
    message_object: Any,
    thread_id: str | int,
    thread_type: ThreadType,
) -> None:
    author_str = str(author_id)
    thread_str = str(thread_id)
    my_uid = str(getattr(client, "uid", ""))

    # Ignore messages sent by the bot itself
    if author_str and author_str == my_uid:
        return

    # Filter group allowlist if specified
    if thread_type == ThreadType.GROUP and app_config.zalo_group_allowlist:
        if thread_str not in [str(g) for g in app_config.zalo_group_allowlist]:
            return

    content = (message or "").strip()
    if not content:
        return

    # Check activation trigger
    # Direct messages (1-1) always trigger the bot
    # Group messages require wake-word/keyword trigger
    is_triggered = False
    if thread_type == ThreadType.USER:
        is_triggered = True
    elif _matches_zalo_keyword(content):
        is_triggered = True

    if not is_triggered:
        return

    if state.zalo_agent is None:
        logger.debug("Zalo agent is not initialized, ignoring message")
        return

    deps = ZaloContextDeps(
        mid=mid,
        author_id=author_str,
        thread_id=thread_str,
        thread_type=thread_type,
        message_object=message_object,
        client=client,
    )

    try:
        # Inform user that bot is typing if method is available
        if hasattr(client, "setTyping"):
            try:
                await client.setTyping(thread_id, thread_type)
            except Exception as e:
                logger.debug(f"Failed to set typing status on Zalo: {e}")

        # Run AI agent
        result = await state.zalo_agent.run(content, deps=deps)
        reply_text = (result.data or "").strip()
        if not reply_text:
            return

        msg_payload = Message(text=reply_text)
        await client.replyMessage(msg_payload, message_object, thread_id, thread_type)
    except Exception as e:
        logger.error(f"Error handling Zalo AI message from {author_str} in {thread_str}: {e}")
