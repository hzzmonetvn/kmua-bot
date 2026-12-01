import asyncio
import html
import time
from dataclasses import dataclass, field
from typing import Any

import pydantic_ai
import pyrogram
from pydantic_ai import (
    Agent,
    UsageLimits,
    UserContent,
)
from pydantic_ai.messages import (
    MULTI_MODAL_CONTENT_TYPES,
    ModelMessage,
    ModelRequest,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolReturnPart,
    UserPromptPart,
)
from pyrogram.client import Client as PyrogramClient
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from waku.common.memory_store import memttlcache
from waku.config import app_config
from waku.i18n import i18n
from waku.logger import logger
from waku.plugins.agent import datatype, provider, state, status
from waku.plugins.agent.datatype import EndTurn
from waku.plugins.agent.output import StreamingOutput, TypingKeepAlive, reply_output
from waku.plugins.agent.prompt import check_needs_multimodal
from waku.plugins.agent.whitelist import is_chat_allowed

_MAX_ERROR_DETAIL_CHARS = 3500


@dataclass
class _TurnTrace:
    """What the turn was doing when it ran out of time.

    A timeout that only says "took too long" cannot be acted on. This records
    the last step the run reached so the reply can name it: which model was
    being called, which tool was in flight, how many model requests and tool
    calls had already happened, and how big the history was.
    """

    started: float = field(default_factory=time.monotonic)
    model_spec: str = ""
    step: str = "chuẩn bị"
    requests: int = 0
    tool_calls: int = 0
    current_tool: str | None = None
    history_messages: int = 0
    history_tokens: int | None = None

    def describe(self, timeout: float) -> str:
        elapsed = time.monotonic() - self.started
        lines = [
            f"model: {self.model_spec or '(không rõ)'}",
            f"dừng ở bước: {self.step}",
            f"đã chạy: {elapsed:.0f}s / giới hạn {timeout:.0f}s",
            f"request model: {self.requests}",
            f"lượt gọi tool: {self.tool_calls}",
        ]
        if self.current_tool:
            lines.append(f"tool đang chạy khi hết giờ: {self.current_tool}")
        if self.history_messages:
            size = f"{self.history_messages} tin"
            if self.history_tokens:
                size += f" (~{self.history_tokens} token)"
            lines.append(f"lịch sử chat: {size}")
        return "\n".join(lines)


def _format_agent_error_detail(exc: BaseException) -> str:
    """Render the full error for the owner-facing reply.

    Includes the exception class, the complete message/body, and the chained
    cause when there is one, so a failing provider or tool can be diagnosed
    from the chat instead of only from the logs.
    """
    parts = [f"{exc.__class__.__name__}: {exc}"]
    cause = exc.__cause__ or exc.__context__
    seen = {id(exc)}
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        parts.append(f"↳ {cause.__class__.__name__}: {cause}")
        cause = cause.__cause__ or cause.__context__
    detail = "\n".join(parts)
    if len(detail) > _MAX_ERROR_DETAIL_CHARS:
        detail = detail[:_MAX_ERROR_DETAIL_CHARS] + "\n…(truncated)"
    return f"<pre>{html.escape(detail)}</pre>"


async def get_chat_model_override(chat_id: int, role: str = "main") -> str | None:
    """Return the per-chat model override spec for the given role, or None if not set."""
    return await memttlcache.get(state.chat_model_override_key(chat_id, role))


async def set_chat_model_override(
    chat_id: int, model_spec: str | None, role: str = "main"
) -> None:
    """Set (or clear, when model_spec is None) the per-chat model override for the given role."""
    key = state.chat_model_override_key(chat_id, role)
    if model_spec is None:
        await memttlcache.delete(key)
    else:
        await memttlcache.set(key, model_spec)


async def get_chat_prompt_override(chat_id: int) -> str | None:
    """Return the per-chat system prompt override, or None if not set."""
    return await memttlcache.get(state.chat_prompt_override_key(chat_id))


async def set_chat_prompt_override(chat_id: int, prompt: str | None) -> None:
    """Set (or clear, when prompt is None) the per-chat system prompt override."""
    key = state.chat_prompt_override_key(chat_id)
    if prompt is None:
        await memttlcache.delete(key)
    else:
        await memttlcache.set(key, prompt)


async def get_chat_effort_override(chat_id: int) -> str | None:
    """Return the per-chat reasoning effort override, or None if not set."""
    return await memttlcache.get(state.chat_effort_override_key(chat_id))


async def set_chat_effort_override(chat_id: int, effort: str | None) -> None:
    """Set (or clear, when effort is None) the per-chat reasoning effort override."""
    key = state.chat_effort_override_key(chat_id)
    if effort is None:
        await memttlcache.delete(key)
    else:
        await memttlcache.set(key, effort)


def _strip_multimodal_history_for_text_model(
    history: list[ModelMessage],
) -> list[ModelMessage]:
    """Return history safe for text-only models.

    A previous image/sticker/audio turn can remain in chat history after the next
    normal text turn switches back to the main model. Text-only providers such as
    DeepSeek reject OpenAI `image_url`/binary parts in historical messages, so we
    keep the conversation shape but replace old multimodal payloads with a short
    text marker.
    """
    sanitized: list[ModelMessage] = []
    for msg in history:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue

        changed = False
        parts = []
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, list):
                content = [
                    "[multimodal content omitted from text-model history]"
                    if isinstance(item, MULTI_MODAL_CONTENT_TYPES)
                    else item
                    for item in part.content
                ]
                changed = changed or content != list(part.content)
                parts.append(UserPromptPart(content=content, timestamp=part.timestamp))
            elif isinstance(part, ToolReturnPart) and part.has_content and isinstance(
                part.content,
                MULTI_MODAL_CONTENT_TYPES,
            ):
                changed = True
                parts.append(
                    ToolReturnPart(
                        tool_name=part.tool_name,
                        content="[multimodal tool content omitted from text-model history]",
                        tool_call_id=part.tool_call_id,
                        metadata=part.metadata,
                        timestamp=part.timestamp,
                        outcome=part.outcome,
                    )
                )
            else:
                parts.append(part)

        if changed:
            sanitized.append(
                ModelRequest(
                    parts=parts,
                    timestamp=msg.timestamp,
                    instructions=msg.instructions,
                    run_id=msg.run_id,
                    conversation_id=msg.conversation_id,
                    metadata=msg.metadata,
                )
            )
        else:
            sanitized.append(msg)
    return sanitized


async def _run_agent_impl(
    agi: Agent[Any, Any],
    client: PyrogramClient,
    message: pyrogram.types.Message,
    user_id: int,
    chat_id: int,
    user_prompt: list[UserContent],
    history: list[ModelMessage],
    deps: Any,
    multimodal_model: Any,
    model: Any,
    lang: str,
    additional_instructions: str | None = None,
    trace: _TurnTrace | None = None,
) -> None:
    """Run the agent with full streaming/non-streaming support, history saving,
    TypingKeepAlive and unified error handling.

    This is the single source of truth for agent execution shared by both
    the normal wake flow and the follow-up flow.
    """

    is_guest_mode = deps.is_guest_mode

    if not is_chat_allowed(chat_id):
        return

    # Pick the multimodal model only when the current turn includes media.
    # Old image/audio/video parts may remain in history, but they must not make
    # later text-only turns keep using the multimodal model forever.
    needs_multimodal = check_needs_multimodal(user_prompt, [])

    override_name = await get_chat_model_override(chat_id, "main")
    multimodal_override = await get_chat_model_override(chat_id, "multimodal")

    effective_multimodal = multimodal_model
    if multimodal_override:
        if multimodal_override.strip().lower() in ("default", "reset", "clear", "none"):
            await set_chat_model_override(chat_id, None, "multimodal")
        else:
            try:
                effective_multimodal = provider.make_chat_model(multimodal_override)
            except Exception as e:
                logger.warning(
                    f"Failed to create multimodal model from override {multimodal_override!r} for chat {chat_id}: {e}. "
                    "Clearing invalid override and falling back to default multimodal model."
                )
                await set_chat_model_override(chat_id, None, "multimodal")
                effective_multimodal = multimodal_model

    use_model = effective_multimodal if needs_multimodal else model
    if override_name:
        if override_name.strip().lower() in ("default", "reset", "clear", "none"):
            await set_chat_model_override(chat_id, None, "main")
        elif needs_multimodal and effective_multimodal:
            use_model = effective_multimodal
        else:
            try:
                use_model = provider.make_chat_model(override_name)
            except Exception as e:
                logger.warning(
                    f"Failed to create main model from override {override_name!r} for chat {chat_id}: {e}. "
                    "Clearing invalid override and falling back to default model."
                )
                await set_chat_model_override(chat_id, None, "main")
                use_model = effective_multimodal if needs_multimodal else model
    is_multimodal_capable = (
        effective_multimodal is not None
        and (needs_multimodal or app_config.agent_model == app_config.agent_model_multimodal)
    )
    model_history = (
        history if is_multimodal_capable else _strip_multimodal_history_for_text_model(history)
    )

    effective_effort = await get_chat_effort_override(chat_id) or app_config.agent_reasoning_effort
    model_settings: dict[str, Any] = {}
    if effective_effort:
        model_settings["thinking"] = effective_effort

    limits = UsageLimits(
        request_limit=app_config.agent_request_limit if app_config.agent_request_limit > 0 else None,
        tool_calls_limit=app_config.agent_tool_calls_limit if app_config.agent_tool_calls_limit > 0 else None,
        total_tokens_limit=app_config.agent_total_tokens_limit if app_config.agent_total_tokens_limit > 0 else None,
    )

    if trace is not None:
        trace.step = "gọi model"
        trace.history_messages = len(model_history)

    try:
        ctx = TypingKeepAlive(client, message) if not is_guest_mode else None
        if ctx is not None:
            await ctx.__aenter__()
        try:
            if app_config.agent_streaming and not is_guest_mode:
                streaming_output: StreamingOutput | None = StreamingOutput(
                    client, message, deps=deps
                )
                await streaming_output.show_thinking_preview()
                output: Any = None
                try:
                    async with agi.iter(
                        model=use_model,
                        instructions=additional_instructions,
                        user_prompt=user_prompt,
                        message_history=model_history,
                        deps=deps,
                        model_settings=model_settings if model_settings else None,
                        usage_limits=limits,
                    ) as agent_run:
                        async for node in agent_run:
                            if Agent.is_model_request_node(node):
                                if trace is not None:
                                    trace.requests += 1
                                    trace.current_tool = None
                                    trace.step = f"chờ model trả lời (request {trace.requests})"
                                async with node.stream(agent_run.ctx) as request_stream:
                                    async for event in request_stream:
                                        if isinstance(event, PartStartEvent):
                                            if isinstance(event.part, TextPart):
                                                if streaming_output is None:
                                                    streaming_output = StreamingOutput(
                                                        client, message, deps=deps
                                                    )
                                                await streaming_output.append_delta(
                                                    event.part.content
                                                )
                                            elif isinstance(event.part, ThinkingPart):
                                                if streaming_output is not None:
                                                    await streaming_output.append_thinking_delta(
                                                        event.part.content
                                                    )
                                        elif isinstance(event, PartDeltaEvent):
                                            if isinstance(event.delta, TextPartDelta):
                                                if streaming_output is None:
                                                    streaming_output = StreamingOutput(
                                                        client, message, deps=deps
                                                    )
                                                await streaming_output.append_delta(
                                                    event.delta.content_delta
                                                )
                                            elif isinstance(event.delta, ThinkingPartDelta):
                                                if streaming_output is not None:
                                                    await streaming_output.append_thinking_delta(
                                                        event.delta.content_delta
                                                    )
                            elif Agent.is_call_tools_node(node):
                                has_tool_calls = False
                                for part in node.model_response.parts:
                                    if part.part_kind == "tool-call":
                                        has_tool_calls = True
                                        if trace is not None:
                                            trace.tool_calls += 1
                                            trace.current_tool = part.tool_name
                                            trace.step = f"chạy tool {part.tool_name}"
                                        logger.debug(
                                            f"Tool call for user {user_id} in chat {chat_id}: "
                                            f"{part.tool_name}"
                                        )
                                if has_tool_calls and streaming_output is not None:
                                    await streaming_output.finalize()
                                    streaming_output = None
                            elif Agent.is_end_node(node):
                                assert agent_run.result is not None, (
                                    "Agent run ended without result"
                                )
                                logger.debug("Agent run ended for user %s in chat %s", user_id, chat_id)
                                output = agent_run.result.output
                                if isinstance(output, EndTurn):
                                    if streaming_output is not None:
                                        await streaming_output.abort()
                                else:
                                    # Check final_result first before sending anything
                                    if (
                                        isinstance(output, str)
                                        and "final_result" in output
                                    ):
                                        if streaming_output is not None:
                                            await streaming_output.abort()
                                        logger.warning(
                                            f"The stupid agent returned 'final_result' as text🤡 for user {user_id}"
                                        )
                                    elif streaming_output is not None:
                                        await streaming_output.finalize()
                                    elif output:
                                        await reply_output(client, message, output, deps=deps)
                        # Save full output for follow-up detection
                        full_output = ""
                        if streaming_output is not None:
                            full_output = streaming_output.current_text
                        elif isinstance(output, str):
                            full_output = output
                        if (
                            full_output
                            and message.chat
                            and message.chat.type
                            in (
                                pyrogram.enums.ChatType.SUPERGROUP,
                                pyrogram.enums.ChatType.GROUP,
                            )
                        ):
                            # Get last reply info from existing BotLastReply if available
                            bot_reply = await memttlcache.get(
                                state.bot_last_reply_key(chat_id)
                            )
                            if bot_reply and isinstance(
                                bot_reply, datatype.BotLastReply
                            ):
                                bot_reply.full_output = full_output
                                await memttlcache.set(
                                    state.bot_last_reply_key(chat_id),
                                    bot_reply,
                                    ttl=300,
                                )
                        await memttlcache.set(
                            state.history_key(chat_id, user_id),
                            agent_run.all_messages(),
                            ttl=app_config.cachettl_agent_history,
                        )
                except asyncio.CancelledError:
                    if streaming_output is not None:
                        await streaming_output.abort()
                    raise
                except Exception:
                    if streaming_output is not None:
                        await streaming_output.abort()
                    raise
            else:
                async with agi.iter(
                    model=use_model,
                    user_prompt=user_prompt,
                    instructions=additional_instructions,
                    message_history=model_history,
                    deps=deps,
                    model_settings=model_settings if model_settings else None,
                    usage_limits=limits,
                ) as agent_run:
                    full_output_parts: list[str] = []
                    output: Any = None
                    async for node in agent_run:
                        if Agent.is_call_tools_node(node):
                            for part in node.model_response.parts:
                                if part.part_kind == "tool-call":
                                    if trace is not None:
                                        trace.tool_calls += 1
                                        trace.current_tool = part.tool_name
                                        trace.step = f"chạy tool {part.tool_name}"
                                    logger.debug(
                                        f"Tool call for user {user_id} in chat {chat_id}: "
                                        f"{part.tool_name}"
                                    )
                                elif part.part_kind == "text" and part.content:
                                    # Check if content is final_result before sending
                                    if "final_result" in part.content:
                                        logger.warning(
                                            f"The stupid agent returned 'final_result' as text🤡 for user {user_id}"
                                        )
                                    else:
                                        full_output_parts.append(part.content)
                        elif Agent.is_model_request_node(node):
                            if trace is not None:
                                trace.requests += 1
                                trace.current_tool = None
                                trace.step = f"chờ model trả lời (request {trace.requests})"
                            for part in node.request.parts:
                                if part.part_kind == "tool-return":
                                    logger.trace(
                                        f"Tool {part.tool_name} returned for user {user_id} in chat {chat_id}"
                                    )
                        elif Agent.is_end_node(node):
                            assert agent_run.result is not None, (
                                "Agent run ended without result"
                            )
                            logger.debug("Agent run ended for user %s in chat %s", user_id, chat_id)
                            output = agent_run.result.output
                            if isinstance(output, str) and "final_result" in output:
                                logger.warning(
                                    f"The stupid agent returned 'final_result' as text🤡 for user {user_id}"
                                )
                            elif isinstance(output, EndTurn):
                                logger.debug(
                                    f"Agent returned EndTurn for user {user_id}"
                                )
                            elif output:
                                # The final result supersedes intermediate tool narration.
                                full_output_parts = [output]
                            if full_output_parts:
                                full_text = "\n".join(full_output_parts)
                                await reply_output(client, message, full_text, deps=deps)
                    # Save full output for follow-up detection
                    full_output = "\n".join(full_output_parts)
                    if (
                        full_output
                        and message.chat
                        and message.chat.type
                        in (
                            pyrogram.enums.ChatType.SUPERGROUP,
                            pyrogram.enums.ChatType.GROUP,
                        )
                    ):
                        bot_reply = await memttlcache.get(
                            state.bot_last_reply_key(chat_id)
                        )
                        if bot_reply and isinstance(bot_reply, datatype.BotLastReply):
                            bot_reply.full_output = full_output
                            await memttlcache.set(
                                state.bot_last_reply_key(chat_id),
                                bot_reply,
                                ttl=300,
                            )
                    await memttlcache.set(
                        state.history_key(chat_id, user_id),
                        agent_run.all_messages(),
                        ttl=app_config.cachettl_agent_history,
                    )
        finally:
            if ctx is not None:
                await ctx.__aexit__(None, None, None)
    except pydantic_ai.exceptions.UsageLimitExceeded as e:
        text = f"Lượt này chạm giới hạn sử dụng: {e}"
        if user_id in app_config.owners and trace is not None:
            detail = trace.describe(app_config.agent_run_timeout)
            text = f"{text}\n\n{_format_agent_error_detail(TimeoutError(detail))}"
        if is_guest_mode:
            await reply_output(client, message, text, deps=deps)
        else:
            await message.reply_text(text)
    except TypeError as e:
        # https://github.com/pydantic/pydantic-ai/issues/527
        # https://github.com/pydantic/pydantic-ai/issues/1813
        # https://github.com/pydantic/pydantic-ai/issues/1746
        logger.exception(f"Agent run error: {e}")
        err_text = i18n.t("bot.msg.agent.errors.too_fast", locale=lang)
        if is_guest_mode:
            await reply_output(client, message, f"{err_text}\n{e}", deps=deps)
        else:
            await message.reply_text(
                f"{err_text}\n<code>{e}</code>",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
    except (
        pydantic_ai.exceptions.ModelHTTPError,
        pydantic_ai.exceptions.ModelAPIError,
    ) as e:
        logger.error(f"Agent HTTP error: {e.__class__.__name__}: {e}")
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        text=i18n.t("bot.button.agent.clear_history", locale=lang),
                        callback_data=f"agent_clear_history:{chat_id}:{user_id}",
                    )
                ]
            ]
        )
        status_code = getattr(e, "status_code", None)
        base = i18n.t("bot.msg.agent.errors.model_http", locale=lang).format(
            code=status_code or "n/a"
        )
        if user_id in app_config.owners:
            base = f"{base}\n\n{_format_agent_error_detail(e)}"
        if is_guest_mode:
            await reply_output(client, message, base, deps=deps)
        else:
            await message.reply_text(base, reply_markup=markup)
    except Exception as e:
        logger.exception(f"Agent run error: {e.__class__.__name__} - {e}")
        err_text = "Mình chưa thực hiện được yêu cầu này."
        if user_id in app_config.owners:
            err_text = f"{err_text}\n\n{_format_agent_error_detail(e)}"
        if is_guest_mode:
            await reply_output(client, message, err_text, deps=deps)
        else:
            await message.reply_text(err_text)


async def run_agent(
    agi: Agent[Any, Any],
    client: PyrogramClient,
    message: pyrogram.types.Message,
    user_id: int,
    chat_id: int,
    user_prompt: list[UserContent],
    history: list[ModelMessage],
    deps: Any,
    multimodal_model: Any,
    model: Any,
    lang: str,
    additional_instructions: str | None = None,
) -> None:
    """Run a turn with a stop button and an optional deadline for the owner."""
    from .tools.control import is_verified_owner

    timeout = app_config.agent_run_timeout
    if timeout <= 0:
        timeout = 0 if is_verified_owner(deps) else 180
    cooldown = app_config.agent_user_cooldown_seconds
    if cooldown > 0 and not deps.is_guest_mode:
        cooldown_key = f"agent_turn_cooldown:{chat_id}:{user_id}"
        try:
            await memttlcache.cache.add(cooldown_key, True, ttl=cooldown)
        except ValueError:
            await message.reply_text("Bạn đang gửi yêu cầu quá nhanh. Vui lòng thử lại sau vài giây.")
            return
    trace = _TurnTrace(
        model_spec=str(getattr(model, "model_name", "") or getattr(model, "model", "") or ""),
    )

    async def execute_turn() -> None:
        await status.show_turn_start(deps)
        await _run_agent_impl(
            agi=agi,
            client=client,
            message=message,
            user_id=user_id,
            chat_id=chat_id,
            user_prompt=user_prompt,
            history=history,
            deps=deps,
            multimodal_model=multimodal_model,
            model=model,
            lang=lang,
            additional_instructions=additional_instructions,
            trace=trace,
        )

    task = asyncio.create_task(execute_turn())
    token, turn = status.track_turn(chat_id, user_id, task)
    deps.stop_turn_token = token
    try:
        if timeout > 0:
            await asyncio.wait_for(task, timeout=timeout)
        else:
            await task
    except asyncio.CancelledError:
        if not turn.stop_requested or asyncio.current_task().cancelling():
            raise
        await message.reply_text(
            "Đã dừng lượt xử lý. Nếu lệnh đã tách khỏi phiên SSH, "
            "tiến trình đó có thể vẫn chạy trên VM."
        )
    except TimeoutError:
        if timeout <= 0:
            raise
        detail = trace.describe(timeout)
        logger.warning(
            f"Agent run timed out after {timeout}s for user {user_id} in chat {chat_id}\n{detail}"
        )
        text = i18n.t("bot.msg.agent.errors.timeout", locale=lang).format(
            seconds=timeout
        )
        # The owner gets the diagnosis; a plain timeout sentence cannot be acted on.
        if user_id in app_config.owners:
            text = f"{text}\n\n{_format_agent_error_detail(TimeoutError(detail))}"
        if deps.is_guest_mode:
            await reply_output(client, message, text, deps=deps)
        else:
            await message.reply_text(text)
    finally:
        status.active_turns.pop(token, None)
        deps.stop_turn_token = None
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await status.clear_status(deps)
