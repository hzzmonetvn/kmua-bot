"""Send one Clawdee reaction per turn and attach a requester-only stop button."""

from __future__ import annotations

import asyncio
import random
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass

from pyrogram import Client, filters, raw
from pyrogram.file_id import FileId, FileType
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from kmua.logger import logger

from . import datatype

_PACK = "Clawdee"
_pack_cache: tuple[float, raw.types.messages.StickerSet] | None = None
# Keep a rotation for recent chats without growing state indefinitely.
_reaction_history: OrderedDict[int, set[int]] = OrderedDict()
_MOODS = (
    (r"\b(?:haha|lol|lmao|buồn cười|hài quá)\b", "😂🤣😆"),
    (r"\b(?:buồn|khóc|thất vọng|sad|crying|sorry)\b", "😢😭🥺😔"),
    (r"\b(?:tức giận|bực|bực mình|angry|annoyed)\b", "😠😡😤"),
    (r"\b(?:chào|cảm ơn|tuyệt|vui quá|hay quá|hello|thanks|great)\b", "😊❤️🥰👋👍"),
    (r"\b(?:khó|lỗi|giúp|phân tích|tại sao|fix|analy[sz]e|why|help)\b", "🤔🧐💭👀"),
)


@dataclass
class ActiveTurn:
    chat_id: int
    user_id: int
    task: asyncio.Task[None]
    stop_requested: bool = False


active_turns: dict[str, ActiveTurn] = {}


def track_turn(chat_id: int, user_id: int, task: asyncio.Task[None]) -> tuple[str, ActiveTurn]:
    token = secrets.token_hex(12)
    turn = ActiveTurn(chat_id, user_id, task)
    active_turns[token] = turn
    return token, turn


# Basic groups stop callback propagation in the middleware at group -100.
@Client.on_callback_query(filters.regex(r"^agent_stop:[0-9a-f]{24}$"), group=-101)
async def stop_turn_callback(_client: Client, query: CallbackQuery) -> None:
    token = (query.data or "").partition(":")[2]
    turn = active_turns.get(token)
    if turn is None or turn.task.done() or turn.stop_requested:
        await query.answer("Tác vụ này không còn chạy hoặc đang dừng.")
        return
    if (
        query.from_user is None
        or query.from_user.is_bot
        or query.from_user.id != turn.user_id
        or query.message is None
        or query.message.chat is None
        or query.message.chat.id != turn.chat_id
    ):
        await query.answer("Chỉ người yêu cầu mới có thể dừng tác vụ này.", show_alert=True)
        return
    turn.stop_requested = True
    turn.task.cancel()
    await query.answer("Đã gửi yêu cầu dừng.")


def _reaction_file_id(pack: raw.types.messages.StickerSet, text: str, chat_id: int) -> str | None:
    documents = {doc.id: doc for doc in pack.documents if isinstance(doc, raw.types.Document)}
    if not documents:
        return None
    used = _reaction_history.setdefault(chat_id, set())
    _reaction_history.move_to_end(chat_id)
    if len(_reaction_history) > 1024:
        _reaction_history.popitem(last=False)
    used.intersection_update(documents)
    remaining = documents.keys() - used
    if not remaining:
        used.clear()
        remaining = set(documents)

    text = text.casefold()
    matches = set()
    for pattern, moods in _MOODS:
        mood_chars = moods.replace("️", "")
        if any(char in text for char in mood_chars) or re.search(pattern, text):
            matches = {
                doc_id for entry in pack.packs
                if any(char in entry.emoticon for char in mood_chars)
                for doc_id in entry.documents if doc_id in remaining
            }
            break
    doc = documents[random.choice(list(matches or remaining))]
    used.add(doc.id)
    return FileId(
        file_type=FileType.STICKER, dc_id=doc.dc_id, media_id=doc.id,
        access_hash=doc.access_hash, file_reference=doc.file_reference,
    ).encode()


async def show_turn_start(deps: datatype.ContextDeps) -> None:
    global _pack_cache
    message = deps.message
    if deps.is_guest_mode or message is None:
        return
    token = getattr(deps, "stop_turn_token", None)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
        "⏹ Dừng tác vụ", callback_data=f"agent_stop:{token}",
    )]]) if token else None
    try:
        async with asyncio.timeout(5):
            now = time.monotonic()
            if _pack_cache is None or _pack_cache[0] <= now:
                pack = await deps.client.invoke(raw.functions.messages.GetStickerSet(
                    stickerset=raw.types.InputStickerSetShortName(short_name=_PACK), hash=0,
                ))
                if not isinstance(pack, raw.types.messages.StickerSet):
                    return
                _pack_cache = (now + 600, pack)
            file_id = _reaction_file_id(_pack_cache[1], message.text or message.caption or "", deps.chat_id)
            if file_id:
                sent = await message.reply_sticker(file_id, reply_markup=markup, disable_notification=True)
                deps.status_message_id = getattr(sent, "id", None)
    except Exception as e:
        _pack_cache = None
        logger.debug(f"Clawdee reaction skipped: {type(e).__name__}")


async def clear_status(deps: datatype.ContextDeps) -> None:
    message_id = getattr(deps, "status_message_id", None)
    if message_id is None:
        return
    deps.status_message_id = None
    try:
        async with asyncio.timeout(5):
            await deps.client.edit_message_reply_markup(
                deps.chat_id, message_id, reply_markup=InlineKeyboardMarkup([]),
            )
    except Exception as e:
        logger.debug(f"Reaction button cleanup skipped: {type(e).__name__}")
