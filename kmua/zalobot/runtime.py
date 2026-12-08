from __future__ import annotations

import asyncio
from pydantic_ai import Agent, RunContext

from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import provider

from . import state
from .client import WakuZaloClient
from .models import ZaloContextDeps
from .utilities import parse_zalo_cookie
from .zlapi.models import ThreadType


def _zalo_persona_prompt(thread_type: ThreadType) -> str:
    if thread_type == ThreadType.GROUP and app_config.agent_group_prompt:
        return app_config.agent_group_prompt
    return app_config.agent_prompt


async def _run_zalo_listener(client: WakuZaloClient) -> None:
    try:
        # Start listening through WebSocket
        if hasattr(client, "_listen_ws"):
            await client._listen_ws(thread=False, reconnect=5)
        elif hasattr(client, "_listen"):
            await client._listen()
    except asyncio.CancelledError:
        logger.debug("Zalo listener task cancelled")
    except Exception as e:
        logger.error(f"Zalo listener error: {e}")
    finally:
        if hasattr(client, "stopListening"):
            try:
                client.stopListening()
            except Exception:
                pass


async def start_zalo_bot() -> None:
    async with state.zalo_lock:
        if state.zalo_task is not None and not state.zalo_task.done():
            logger.debug("Zalo bot is already running or connecting")
            return
        if state.zalo_task is not None or state.zalo_client is not None:
            await stop_zalo_bot()

        if not app_config.zalo_enabled:
            logger.debug("Zalo bot disabled")
            return

        if not app_config.zalo_cookie or not app_config.zalo_imei:
            logger.warning("Zalo bot enabled but zalo_cookie or zalo_imei is empty")
            return

        if not app_config.agent or not app_config.agent_model:
            logger.warning("Zalo bot requires agent=true and agent_model")
            return

        cookies_dict = parse_zalo_cookie(app_config.zalo_cookie)
        if not cookies_dict:
            logger.error("Failed to parse zalo_cookie: empty cookies dict")
            return

        # Initialize AI Agent
        state.zalo_agent = Agent(
            model=provider.make_chat_model(app_config.agent_model),
            output_type=str,
            retries=3,
        )

        @state.zalo_agent.instructions
        async def _zalo_agent_instructions(ctx: RunContext[ZaloContextDeps]) -> str:
            thread_type = ctx.deps.thread_type
            persona = _zalo_persona_prompt(thread_type)
            return (
                f"{persona}\n\n"
                "Zalo style: Keep Waku's cute, playful chat style. "
                "Always reply in natural Vietnamese (tiếng Việt). "
                "Use natural emojis/emoticons in most casual replies (1-3 emojis), "
                "but do not spam them or add them to serious/error messages."
            )

        # Initialize Zalo client and start background listener task
        try:
            client = WakuZaloClient(
                imei=app_config.zalo_imei,
                session_cookies=cookies_dict,
                user_agent=app_config.zalo_user_agent,
            )
            # Fetch login info / secret key if needed
            if hasattr(client, "_state"):
                await client._state.login(
                    phone="",
                    password="",
                    imei=app_config.zalo_imei,
                    session_cookies=cookies_dict,
                    user_agent=app_config.zalo_user_agent,
                )
                client.uid = getattr(client._state, "user_id", None)
            state.zalo_client = client
            state.zalo_task = asyncio.create_task(_run_zalo_listener(client))
            logger.success("Zalo bot background task started")
        except Exception as e:
            logger.error(f"Failed to initialize Zalo client: {e}")
            await stop_zalo_bot()


async def stop_zalo_bot() -> None:
    # Cancel all in-flight message processing tasks
    if state.zalo_message_tasks:
        for task in list(state.zalo_message_tasks):
            task.cancel()
        state.zalo_message_tasks.clear()

    if state.zalo_task is not None:
        state.zalo_task.cancel()
        try:
            await asyncio.wait_for(state.zalo_task, timeout=3.0)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
        state.zalo_task = None

    if state.zalo_client is not None:
        if hasattr(state.zalo_client, "stopListening"):
            try:
                state.zalo_client.stopListening()
            except Exception:
                pass
        state.zalo_client = None

    state.zalo_agent = None
    logger.info("Zalo bot stopped")


def get_zalo_runtime_status() -> str:
    status = state.runtime_status()
    if state.zalo_client is not None and getattr(state.zalo_client, "uid", None):
        return f"{status} as {state.zalo_client.uid}"
    return status
