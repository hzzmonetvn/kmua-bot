import asyncio
import secrets
from datetime import datetime

import aiohttp
import pyrogram
from pyrogram import raw
from pyrogram.client import Client as PyrogramClient

from kmua.common.memory_store import memttlcache
from kmua.common.rich_message import (
    message_plain_text,
    rich_html_plain_text,
    send_rich_message,
)
from kmua.common.utils import GROUP_CHAT_TYPES
from kmua.config import app_config
from kmua.logger import logger
from kmua.plugins.agent import datatype, state
from kmua.plugins.agent.styling import (
    convert_md_chunks,
    convert_rich_md,
    split_plain_text,
)

# A rich send that keeps failing (unsupported client, server-side outage) is
# paused for a while: every attempt otherwise costs a failed request before
# the plain fallback.
_RICH_FAILURE_LIMIT = 3
_RICH_FAILURE_TTL = 300
_RICH_FAILURE_KEY = "agent_rich_failures"
_RICH_DISABLED_KEY = "agent_rich_disabled"

# Streaming previews stay within these Bot API limits; the final answer may be
# longer and is delivered through the rich/plain reply path instead.
TELEGRAM_SAFE_MESSAGE_LENGTH = 4096
TELEGRAM_RICH_MESSAGE_LENGTH = 8192
_OFFICIAL_DRAFT_UNSUPPORTED_PEERS: set[tuple[str | None, int]] = set()


async def _rich_output_enabled() -> bool:
    if not app_config.agent_rich_output:
        return False
    return not await memttlcache.get(_RICH_DISABLED_KEY, False)


async def _note_rich_result(sent: bool) -> None:
    if sent:
        await memttlcache.delete(_RICH_FAILURE_KEY)
        await memttlcache.delete(_RICH_DISABLED_KEY)
        return
    failures = int(await memttlcache.get(_RICH_FAILURE_KEY, 0) or 0) + 1
    await memttlcache.set(_RICH_FAILURE_KEY, failures, ttl=_RICH_FAILURE_TTL)
    if failures >= _RICH_FAILURE_LIMIT:
        logger.warning(
            f"Rich message output paused for {_RICH_FAILURE_TTL}s after "
            f"{failures} consecutive send failures"
        )
        await memttlcache.set(_RICH_DISABLED_KEY, True, ttl=_RICH_FAILURE_TTL)


async def _send_rich_payloads(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    payloads: list[pyrogram.types.InputRichMessage],
) -> tuple[int, int | None]:
    """Send rich payloads in order, stopping at the first failure.

    Returns (delivered count, last delivered message id); callers deliver the
    undelivered tail through the plain text path.
    """
    chat = message.chat
    if not payloads or chat is None or chat.id is None:
        return 0, None
    chat_id = chat.id
    last_id: int | None = None
    for index, payload in enumerate(payloads):
        try:
            last_id = await send_rich_message(
                client,
                chat_id,
                payload.write(),
                reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
                message_thread_id=message.message_thread_id,
                direct_messages_topic_id=message.direct_messages_topic_id,
            )
        except Exception as e:
            logger.warning(f"Rich message send failed: {e.__class__.__name__} - {e}")
            await _note_rich_result(False)
            return index, last_id
    await _note_rich_result(True)
    return len(payloads), last_id


async def _send_rich_tail_plain(
    message: pyrogram.types.Message,
    payloads: list[pyrogram.types.InputRichMessage],
) -> None:
    text = "\n\n".join(
        part
        for part in (
            rich_html_plain_text(payload.html or payload.markdown or "")
            for payload in payloads
        )
        if part
    )
    if not text:
        return
    for chunk in split_plain_text(text):
        try:
            await message.reply_text(chunk)
        except Exception as e:
            logger.error(
                f"Failed to send rich fallback text: {e.__class__.__name__} - {e}"
            )
            return


async def _send_plain_reply(
    message: pyrogram.types.Message,
    markdown: str,
) -> pyrogram.types.Message | None:
    """Send markdown as plain text + entities.

    Only splits when the converted text exceeds Telegram's per-message limit;
    a chunk that fails twice is skipped so later chunks still go out. Returns
    the last delivered message, and raises when nothing could be delivered.
    """
    last_msg: pyrogram.types.Message | None = None
    last_error: Exception | None = None
    for plain, entities in convert_md_chunks(markdown):
        try:
            last_msg = await message.reply_text(plain, entities=entities)
            last_error = None
        except Exception as e:
            logger.warning(f"Send failed: {e.__class__.__name__} - {e}")
            try:
                last_msg = await message.reply_text(plain)
                last_error = None
            except Exception as e:
                logger.error(f"Send failed: {e.__class__.__name__} - {e}")
                last_error = e
    if last_msg is None and last_error is not None:
        raise last_error
    return last_msg


async def reply_output(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    text: str,
):
    if message.chat is None:
        return
    is_group_chat = message.chat.type in GROUP_CHAT_TYPES
    user = message.sender_chat or message.from_user
    if not text.strip():
        return
    try:
        last_reply_id: int | None = None
        last_reply_msg: pyrogram.types.Message | None = None
        last_reply_text = ""
        if await _rich_output_enabled():
            payloads = convert_rich_md(text)
            sent_count, last_reply_id = await _send_rich_payloads(
                client, message, payloads
            )
            if sent_count:
                last_reply_text = text
            if 0 < sent_count < len(payloads):
                await _send_rich_tail_plain(message, payloads[sent_count:])
        if not last_reply_text:
            last_reply_msg = await _send_plain_reply(message, text)
            last_reply_text = text
        last_reply_message_id = last_reply_id or (
            last_reply_msg.id if last_reply_msg else None
        )
        if (
            last_reply_message_id
            and last_reply_text
            and is_group_chat
            and user
            and user.id
        ):
            bot_reply = datatype.BotLastReply(
                message_id=last_reply_message_id,
                reply_to_user_id=user.id,
                reply_to_message_id=message.id,
                reply_text=last_reply_text,
                original_user_message=message_plain_text(message),
                timestamp=datetime.now().timestamp(),
            )
            _chat = message.chat
            _chat_id = _chat.id if _chat else None
            if _chat_id:
                await memttlcache.set(
                    state.bot_last_reply_key(_chat_id),
                    bot_reply,
                    ttl=300,
                )
    except Exception as e:
        logger.error(f"Error replying message: {e.__class__.__name__} - {e}")


class OfficialRichDraftStreamer:
    """Best-effort live "AI typing" draft through Telegram's rich draft API.

    Newer clients render this as a streaming preview without repeatedly editing
    a normal message. When the call is unavailable or rejected, callers fall
    back to the edit-message preview in `StreamingOutput`.
    """

    UPDATE_INTERVAL = 1.0

    def __init__(self, client: PyrogramClient, message: pyrogram.types.Message):
        self.client = client
        self.message = message
        self.current_text = ""
        self.is_thinking = True
        self.random_id = secrets.randbelow(2147483647 - 1) + 1
        self._task: asyncio.Task | None = None
        self._stop = False
        self.supported: bool | None = None

    def _get_draft_markdown(self) -> str:
        text = self.current_text.strip()
        if not text or text == "Thinking..." or self.is_thinking:
            return "<tg-thinking>Thinking...</tg-thinking>"
        return (
            "<tg-thinking>Thinking...</tg-thinking>\n\n"
            f"{text[: TELEGRAM_RICH_MESSAGE_LENGTH - 100]}"
        )

    async def _send_draft(self) -> bool:
        chat = self.message.chat
        if chat is None:
            return False
        business_connection_id = getattr(self.message, "business_connection_id", None)
        peer_key = (business_connection_id, chat.id)
        if peer_key in _OFFICIAL_DRAFT_UNSUPPORTED_PEERS:
            self.supported = False
            return False

        content = self._get_draft_markdown()

        if not business_connection_id and app_config.token:
            try:
                url = (
                    f"https://api.telegram.org/bot{app_config.token}"
                    "/sendRichMessageDraft"
                )
                payload = {
                    "chat_id": chat.id,
                    "draft_id": self.random_id,
                    "rich_message": {"markdown": content},
                    "can_stop": True,
                }
                thread_id = getattr(self.message, "message_thread_id", None)
                if thread_id:
                    payload["message_thread_id"] = thread_id
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url,
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=2.5),
                    ) as resp:
                        if resp.status == 200:
                            self.supported = True
                            return True
                        if resp.status == 400:
                            data = await resp.json()
                            if "TEXTDRAFT_PEER_INVALID" in data.get("description", ""):
                                _OFFICIAL_DRAFT_UNSUPPORTED_PEERS.add(peer_key)
                                self.supported = False
                                return False
            except Exception as e:
                logger.debug(f"Bot API sendRichMessageDraft error: {e}")

        try:
            peer = await self.client.resolve_peer(chat.id)
            action = raw.types.InputSendMessageRichMessageDraftAction(
                random_id=self.random_id,
                rich_message=raw.types.InputRichMessageMarkdown(
                    markdown=content[:TELEGRAM_RICH_MESSAGE_LENGTH]
                ),
            )
            await self.client.invoke(
                raw.functions.messages.SetTyping(
                    peer=peer,
                    action=action,
                    top_msg_id=getattr(self.message, "message_thread_id", None),
                ),
                business_connection_id=business_connection_id,
            )
            self.supported = True
            return True
        except Exception as e:
            self.supported = False
            if e.__class__.__name__ == "TextdraftPeerInvalid":
                _OFFICIAL_DRAFT_UNSUPPORTED_PEERS.add(peer_key)
            logger.debug(
                "Official rich draft streaming unavailable; falling back to "
                f"message edits: {e.__class__.__name__} - {e}"
            )
            return False

    async def _loop(self):
        while not self._stop:
            if not await self._send_draft():
                break
            await asyncio.sleep(self.UPDATE_INTERVAL)

    async def start(self) -> bool:
        if self._task is not None:
            return self.supported is not False
        if not await self._send_draft():
            return False
        self._task = asyncio.create_task(self._loop())
        return True

    def update(self, text: str) -> None:
        self.current_text = text

    def set_thinking(self, is_thinking: bool) -> None:
        self.is_thinking = is_thinking

    async def stop(self) -> None:
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


class TypingKeepAlive:
    """Standalone context manager that keeps the TYPING action going
    independently of the agent run, so typing continues during tool calls too.
    """

    CHAT_ACTION_INTERVAL = 4

    def __init__(self, client: PyrogramClient, message: pyrogram.types.Message):
        self.client = client
        self.message = message
        self._stop = False
        self._task: asyncio.Task | None = None

    async def _loop(self):
        chat = self.message.chat
        chat_id = chat.id if chat else None
        if not chat_id:
            return
        first = True
        while not self._stop:
            try:
                if not first:
                    await asyncio.sleep(self.CHAT_ACTION_INTERVAL)
                    if self._stop:
                        break
                first = False
                await self.client.send_chat_action(
                    chat_id=chat_id,
                    action=pyrogram.enums.ChatAction.TYPING,
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"TypingKeepAlive: error sending chat action: {e}")
                break

    def start(self):
        self._stop = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        self._stop = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def __aenter__(self):
        self.start()
        return self

    async def __aexit__(self, *_):
        await self.stop()


class StreamingOutput:
    """Preview deltas through edits or the official rich draft, then finalize.

    Telegram's edit rate limit and the final message length drive the whole
    design: previews are truncated to the safe text limit, `reply_output`
    handles the authoritative final delivery.
    """

    STREAM_EDIT_INTERVAL = 1.5
    MAX_PREVIEW_LENGTH = TELEGRAM_SAFE_MESSAGE_LENGTH
    MAX_EDIT_COUNT = 20
    MAX_TOTAL_TIME = 120.0

    def __init__(
        self,
        client: PyrogramClient,
        message: pyrogram.types.Message,
        deps: "datatype.ContextDeps | None" = None,
    ):
        self.client = client
        self.message = message
        self.deps = deps
        self.current_text = ""
        self._last_sent_text = ""
        self.reply_message: pyrogram.types.Message | None = None
        self.last_edit_time = 0.0
        self.edit_count = 0
        self.start_time = 0.0
        self.is_group_chat = message.chat and message.chat.type in GROUP_CHAT_TYPES
        self.user = message.sender_chat or message.from_user
        self._edit_task: asyncio.Task | None = None
        self._start_task: asyncio.Task | None = None
        self._stop = False
        self.is_guest = bool(getattr(message, "guest_query_id", None))
        self.official_draft = OfficialRichDraftStreamer(client, message)
        self._legacy_preview_started = False

    async def _do_edit(self, text: str):
        if not self.reply_message:
            return
        try:
            chat = self.reply_message.chat
            if chat is None:
                return
            # Plain text during streaming: partially-formed markdown would
            # render as broken entities.
            self.reply_message = await self.client.edit_message_text(
                chat_id=chat.id,
                message_id=self.reply_message.id,
                text=text[: self.MAX_PREVIEW_LENGTH],
                parse_mode=pyrogram.enums.ParseMode.DISABLED,
                business_connection_id=getattr(
                    self.message, "business_connection_id", None
                ),
            )
            self._last_sent_text = text
            self.last_edit_time = asyncio.get_running_loop().time()
            self.edit_count += 1
        except pyrogram.errors.exceptions.bad_request_400.MessageNotModified:
            self._last_sent_text = text
        except pyrogram.errors.exceptions.bad_request_400.MessageTooLong:
            await self._send_new_message(text)
        except Exception as e:
            logger.error(f"Error editing message: {e.__class__.__name__} - {e}")

    def _is_within_limits(self) -> bool:
        current_time = asyncio.get_running_loop().time()
        if self.start_time == 0.0:
            self.start_time = current_time
        if current_time - self.start_time > self.MAX_TOTAL_TIME:
            logger.warning(f"Streaming output exceeded max time {self.MAX_TOTAL_TIME}s")
            return False
        if self.edit_count >= self.MAX_EDIT_COUNT:
            logger.warning(
                f"Streaming output exceeded max edit count {self.MAX_EDIT_COUNT}"
            )
            return False
        return True

    async def _send_new_message(self, text: str) -> bool:
        preview_text = text[: self.MAX_PREVIEW_LENGTH]
        if not preview_text.strip():
            return False
        try:
            self.reply_message = await self.message.reply_text(preview_text)
        except Exception as e:
            logger.warning(f"Send preview failed in streaming: {e}")
            return False
        self._last_sent_text = text
        self.last_edit_time = asyncio.get_running_loop().time()
        self.edit_count += 1
        return True

    async def _edit_loop(self):
        while not self._stop:
            await asyncio.sleep(self.STREAM_EDIT_INTERVAL)
            if self._stop or not self._is_within_limits():
                break
            text = self.current_text
            if not text.strip() or text == self._last_sent_text:
                continue
            await self._do_edit(text)

    async def _start(self):
        if self.is_guest:
            return
        if not await self._send_new_message(self.current_text):
            return
        self._edit_task = asyncio.create_task(self._edit_loop())

    async def append_delta(self, delta: str):
        if not delta:
            return
        self.current_text += delta
        if self.is_guest:
            return
        if self.start_time == 0.0 and self.current_text.strip():
            self.start_time = asyncio.get_running_loop().time()
            self._stop = False
        self.official_draft.set_thinking(False)
        self.official_draft.update(self.current_text)
        if self.reply_message is None and not self._legacy_preview_started:
            if await self.official_draft.start():
                return
            self._legacy_preview_started = True
            self._start_task = asyncio.create_task(self._start())

    async def finalize(self):
        self._stop = True
        await self.official_draft.stop()
        if self._start_task and not self._start_task.done():
            try:
                await self._start_task
            except Exception as e:
                logger.warning(f"Streaming preview start task error: {e}")
        if self._edit_task and not self._edit_task.done():
            self._edit_task.cancel()
            try:
                await self._edit_task
            except asyncio.CancelledError:
                pass
        if self.is_guest:
            if self.current_text:
                from kmua.plugins.agent.guest_mode import answer_guest_query

                await answer_guest_query(
                    self.client, self.message, self.current_text, deps=self.deps
                )
            return
        if not self.reply_message:
            if self.current_text.strip():
                await reply_output(self.client, self.message, self.current_text)
            return
        # The preview is truncated plain text; final delivery sends the complete
        # answer through the rich/plain reply path.
        if self.current_text.strip():
            await reply_output(self.client, self.message, self.current_text)

    async def abort(self):
        self._stop = True
        await self.official_draft.stop()
        for task in (self._start_task, self._edit_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

