"""Live progress notices while the agent works.

A slow tool — a VM boot, a web search, a package install — looks identical to a
hung bot from the chat's side. This keeps one editable message per turn and
rewrites it as each tool starts and finishes, so the user can see what is
happening without a stream of separate messages.

Edits are throttled because Telegram rejects rapid edits to the same message.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from waku.config import app_config
from waku.logger import logger

from . import datatype

_EDIT_INTERVAL_SECONDS = 2.5
_MAX_STATUS_CHARS = 300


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


def _stop_button(deps: datatype.ContextDeps) -> InlineKeyboardMarkup | None:
    token = getattr(deps, "stop_turn_token", None)
    if not token:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Dừng tác vụ", callback_data=f"agent_stop:{token}")]])


# Tool name -> (running text, done text). Anything not listed gets a generic line.
_TOOL_LABELS: dict[str, tuple[str, str]] = {
    "sandbox_exec": ("🖥️ Khởi tạo VM rồi chạy: {arg}", "🖥️ Đã chạy xong: {arg}"),
    "read_file_via_vm": ("📄 Đang đọc file trên VM…", "📄 Đã đọc xong file"),
    "websearch": ("🔎 Đang tìm kiếm: {arg}…", "🔎 Đã tìm kiếm xong"),
    "webfetch": ("🌐 Đang đọc trang web: {arg}…", "🌐 Đã đọc xong trang"),
    "generate_image": ("🎨 Đang tạo ảnh…", "🎨 Đã tạo xong ảnh"),
    "edit_image": ("🎨 Đang sửa ảnh…", "🎨 Đã sửa xong ảnh"),
    "generate_video": ("🎬 Đang tạo video…", "🎬 Đã tạo xong video"),
    "nine_router_chat": ("🤖 Đang gọi model qua 9router…", "🤖 Đã gọi xong model"),
    "nine_router_models": ("📚 Đang lấy danh sách model…", "📚 Đã lấy xong danh sách"),
    "generate_sticker": ("🖼️ Đang tạo sticker…", "🖼️ Đã tạo xong sticker"),
}

_ARG_KEYS = ("query", "url", "command", "prompt", "question")


def _short(value: str, limit: int = 120) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _arg_from(tool_args: dict[str, Any]) -> str:
    for key in _ARG_KEYS:
        if tool_args.get(key):
            return _short(tool_args[key])
    return ""


def _line(tool_name: str, running: bool, tool_args: dict[str, Any]) -> str:
    labels = _TOOL_LABELS.get(tool_name)
    if labels is None:
        readable = tool_name.replace("_", " ")
        return f"⚙️ Đang dùng {readable}…" if running else f"⚙️ Đã dùng xong {readable}"
    template = labels[0] if running else labels[1]
    if tool_name == "sandbox_exec" and running and app_config.agent_sandbox_host == "ssh.instabox.sh":
        template = "🖥️ Đang gửi lệnh qua SSH tới Instabox: {arg}"
    arg = _arg_from(tool_args)
    return template.format(arg=arg) if arg else template.replace(": {arg}", "")


async def _send(deps: datatype.ContextDeps, text: str) -> None:
    message = deps.message
    if message is None:
        return
    try:
        async with asyncio.timeout(5):
            sent = await deps.client.send_message(deps.chat_id, text, reply_markup=_stop_button(deps))
    except Exception as e:
        logger.debug(f"Status notice failed: {e.__class__.__name__}: {e}")
        return
    deps.status_message_id = getattr(sent, "id", None)


async def _edit(deps: datatype.ContextDeps, text: str) -> None:
    if getattr(deps, "status_message_id", None) is None:
        await _send(deps, text)
        return
    now = time.monotonic()
    if now - getattr(deps, "status_last_edit", 0.0) < _EDIT_INTERVAL_SECONDS:
        return
    deps.status_last_edit = now
    try:
        async with asyncio.timeout(5):
            await deps.client.edit_message_text(
                chat_id=deps.chat_id,
                message_id=deps.status_message_id,
                text=text,
                reply_markup=_stop_button(deps),
            )
    except Exception as e:
        # "message is not modified" and rate limits are normal; drop silently.
        logger.debug(f"Status edit skipped: {e.__class__.__name__}: {e}")


async def show_turn_start(deps: datatype.ContextDeps) -> None:
    if not deps.is_guest_mode and getattr(deps, "message", None) is not None:
        await _send(deps, "⏳ Đang xử lý yêu cầu…")


async def notify_tool_start(
    deps: datatype.ContextDeps, tool_name: str, tool_args: dict[str, Any]
) -> None:
    """Show what the agent just started doing."""
    if deps.is_guest_mode:
        return
    text = _short(_line(tool_name, True, tool_args), _MAX_STATUS_CHARS)
    if getattr(deps, "status_message_id", None) is None:
        await _send(deps, text)
    else:
        await _edit(deps, text)


async def notify_tool_end(
    deps: datatype.ContextDeps, tool_name: str, tool_args: dict[str, Any]
) -> None:
    """Update the same message once the tool returns."""
    if deps.is_guest_mode or getattr(deps, "status_message_id", None) is None:
        return
    await _edit(deps, _short(_line(tool_name, False, tool_args), _MAX_STATUS_CHARS))


async def clear_status(deps: datatype.ContextDeps) -> None:
    """Remove the status message so the final reply stands alone."""
    message_id = getattr(deps, "status_message_id", None)
    if message_id is None:
        return
    deps.status_message_id = None
    try:
        async with asyncio.timeout(5):
            await deps.client.delete_messages(deps.chat_id, message_id)
    except Exception as e:
        logger.debug(f"Status cleanup skipped: {e.__class__.__name__}: {e}")


__all__ = ["clear_status", "notify_tool_end", "notify_tool_start"]
