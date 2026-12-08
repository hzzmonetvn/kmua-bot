import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from kmua.enums import ChatID

import pyrogram
from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from kmua import database
from kmua.config import app_config, reload_config
from kmua.logger import logger

_RESTART_DELAY_SECONDS = 2
_PENDING_RELOAD_STATUS_PATH = Path("data/pending_reload_status.json")
_RELOAD_CALLBACK_PREFIX = "reload_cfg"
_RESTART_CALLBACK_PREFIX = "restart_owner"
_CONFIRM_TTL_SECONDS = 300
_PENDING_CONFIRMATIONS: dict[tuple[int, int], tuple[int, str, float]] = {}


def _restart_supported() -> bool:
    return os.environ.get("WAKU_SUPERVISED_RESTART") == "1"


def _format_changed_fields(changed: list[str]) -> str:
    if not changed:
        return "<i>Không có field nào thay đổi.</i>"
    return "\n".join(f"• <code>{field}</code>" for field in changed)


def _reload_status_text(status: str, changed: list[str], footer: str) -> str:
    icon = "✅" if "success" in status.lower() else "🔄"
    changed_count = f"{len(changed)} fields" if changed else "No fields changed"
    return "\n".join(
        [
            f"<b>{icon} Waku Reload</b>",
            "",
            f"<b>Status:</b> <code>{status}</code>",
            f"<b>Changed:</b> <code>{changed_count}</code>",
            "",
            _format_changed_fields(changed),
            "",
            f"<i>{footer}</i>",
        ]
    )


def _reload_confirm_text(user_id: int) -> str:
    return "\n".join(
        [
            "<b>🔄 Xác nhận reload</b>",
            "",
            "Reload sẽ đọc lại config và restart bot để áp dụng runtime settings.",
            f"<code>User ID: {user_id}</code>",
            "",
            "Bấm ✅ để tiếp tục hoặc ❌ để huỷ.",
        ]
    )


def _reload_confirm_markup(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅", callback_data=f"{_RELOAD_CALLBACK_PREFIX} confirm {user_id}"
                ),
                InlineKeyboardButton(
                    "❌", callback_data=f"{_RELOAD_CALLBACK_PREFIX} cancel {user_id}"
                ),
            ]
        ]
    )


def _is_bot_message(message: pyrogram.types.Message) -> bool:
    """True for a message the bot itself sent.

    Telegram often omits ``from_user`` on the message returned by
    ``send_message``, so an absent sender is a bot message, not a forged one.
    """
    return message.from_user is None or message.from_user.is_bot


def _real_user(user: pyrogram.types.User | None) -> bool:
    return bool(
        user is not None
        and not user.is_bot
        and user.id not in {ChatID.ANONYMOUS_ADMIN, ChatID.FAKE_CHANNEL}
    )


async def _is_reload_admin(user: pyrogram.types.User | None) -> bool:
    if not _real_user(user):
        return False
    db_user = await database.get_user_by_id(user.id)
    return bool(db_user and (db_user.is_bot_global_admin or user.id in app_config.owners))


def _register_confirmation(message: pyrogram.types.Message, user_id: int, action: str) -> None:
    now = time.monotonic()
    for key, pending in list(_PENDING_CONFIRMATIONS.items()):
        if pending[2] + _CONFIRM_TTL_SECONDS <= now:
            _PENDING_CONFIRMATIONS.pop(key, None)
    _PENDING_CONFIRMATIONS[(message.chat.id, message.id)] = (user_id, action, now)


def _consume_confirmation(message: pyrogram.types.Message, user_id: int, action: str) -> bool:
    pending = _PENDING_CONFIRMATIONS.pop((message.chat.id, message.id), None)
    return bool(
        pending
        and pending[0] == user_id
        and pending[1] == action
        and pending[2] + _CONFIRM_TTL_SECONDS > time.monotonic()
    )


async def request_owner_restart(client: Client, requester_id: int) -> pyrogram.types.Message:
    if requester_id not in app_config.owners:
        raise PermissionError("Only a designated owner can request a restart")
    if not _restart_supported():
        raise RuntimeError("Restart requires a supervised deployment")
    message = await client.send_message(
        requester_id,
        "<b>🔄 Xác nhận restart</b>\n\nBot sẽ restart mà không reload config.\n\nBấm ✅ để tiếp tục hoặc ❌ để huỷ.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅", callback_data=f"{_RESTART_CALLBACK_PREFIX} confirm"),
            InlineKeyboardButton("❌", callback_data=f"{_RESTART_CALLBACK_PREFIX} cancel"),
        ]]),
        parse_mode=ParseMode.HTML,
    )
    if message.chat.id != requester_id or not _is_bot_message(message):
        raise ValueError("Restart confirmation was not sent by the bot to owner chat")
    _register_confirmation(message, requester_id, "restart")
    return message


async def _save_pending_reload_status(
    reply: pyrogram.types.Message,
    user_id: int,
    changed: list[str],
) -> None:
    _PENDING_RELOAD_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "chat_id": reply.chat.id,
        "message_id": reply.id,
        "user_id": user_id,
        "changed": changed,
        "created_at": datetime.now(UTC).isoformat(),
    }
    _PENDING_RELOAD_STATUS_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def complete_pending_reload_status(client: Client) -> None:
    if not _PENDING_RELOAD_STATUS_PATH.exists():
        return
    try:
        payload = json.loads(_PENDING_RELOAD_STATUS_PATH.read_text(encoding="utf-8"))
        changed = list(payload.get("changed") or [])
        await client.edit_message_text(
            chat_id=payload["chat_id"],
            message_id=payload["message_id"],
            text=_reload_status_text(
                "Restarted successfully",
                changed,
                "Runtime settings are now active.",
            ),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        logger.info(
            "Completed pending /reload status message: "
            f"chat={payload['chat_id']} message={payload['message_id']}"
        )
    except Exception as e:
        logger.warning(f"Failed to complete pending /reload status: {e.__class__.__name__}: {e}")
    finally:
        try:
            _PENDING_RELOAD_STATUS_PATH.unlink(missing_ok=True)
        except Exception as e:
            logger.debug(f"Failed to delete pending /reload status file: {e}")


async def _exit_after_reload(user_id: int) -> None:
    await asyncio.sleep(_RESTART_DELAY_SECONDS)
    logger.warning(f"Restarting process after /reload by {user_id}")
    os._exit(0)


def _is_authorized_reload_user(
    query: pyrogram.types.CallbackQuery, expected_user_id: int
) -> bool:
    return query.from_user is not None and query.from_user.id == expected_user_id


@Client.on_message(pyrogram.filters.command("reload"), group=0)
async def reload_command(client: Client, message: pyrogram.types.Message):
    user = message.from_user
    if message.sender_chat is not None or not await _is_reload_admin(user):
        await message.reply_text("Permission denied")
        return

    reply = await message.reply_text(
        _reload_confirm_text(user.id),
        reply_markup=_reload_confirm_markup(user.id),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        quote=True,
    )
    _register_confirmation(reply, user.id, "reload")


@Client.on_callback_query(
    pyrogram.filters.regex(rf"^{_RELOAD_CALLBACK_PREFIX}\s+(confirm|cancel)\s+\d+$"),
    group=0,
)
async def reload_callback(client: Client, query: pyrogram.types.CallbackQuery):
    if query.message is None or query.data is None:
        return
    data = str(query.data).split()
    action = data[1]
    expected_user_id = int(data[2])
    if (
        query.message.sender_chat is not None
        or query.message.from_user is None
        or not query.message.from_user.is_bot
        or not _is_authorized_reload_user(query, expected_user_id)
        or not await _is_reload_admin(query.from_user)
        or not _consume_confirmation(query.message, expected_user_id, "reload")
    ):
        await query.answer("Xác nhận không hợp lệ hoặc đã hết hạn.", show_alert=True, cache_time=0)
        return

    if action == "cancel":
        try:
            await query.message.edit_text(
                "<b>❌ Waku Reload</b>\n\n<i>Đã huỷ reload.</i>",
                reply_markup=None,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except MessageNotModified:
            pass
        await query.answer("Đã huỷ")
        return

    if not _restart_supported():
        await query.answer("Restart cần supervisor; không thể tiếp tục.", show_alert=True, cache_time=0)
        return
    await query.answer("Đang reload...")
    success, msg, changed = reload_config()
    if not success:
        await query.message.edit_text(
            f"<b>❌ Waku Reload</b>\n\n<code>{msg}</code>",
            reply_markup=None,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    if changed:
        logger.info(
            f"Config reload validated by {expected_user_id}, changed fields: {', '.join(changed)}"
        )
    await query.message.edit_text(
        _reload_status_text(
            "Restarting...",
            changed,
            "Bot is restarting to apply runtime settings.",
        ),
        reply_markup=None,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await _save_pending_reload_status(query.message, expected_user_id, changed)
    asyncio.create_task(_exit_after_reload(expected_user_id))


@Client.on_callback_query(
    pyrogram.filters.regex(rf"^{_RESTART_CALLBACK_PREFIX}\s+(confirm|cancel)$"),
    group=0,
)
async def restart_owner_callback(client: Client, query: pyrogram.types.CallbackQuery):
    if query.message is None or query.data is None:
        return
    caller_id = query.from_user.id if query.from_user is not None else None
    if (
        caller_id not in app_config.owners
        or query.message.chat.id != caller_id
        or query.from_user is None
        or query.from_user.is_bot
        or query.message.sender_chat is not None
        or not _is_bot_message(query.message)
        or not _consume_confirmation(query.message, caller_id, "restart")
    ):
        await query.answer("Xác nhận không hợp lệ hoặc đã hết hạn.", show_alert=True, cache_time=0)
        return

    action = str(query.data).split()[1]
    if action == "cancel":
        await query.message.edit_text("<b>❌ Waku Restart</b>\n\n<i>Đã huỷ restart.</i>", reply_markup=None, parse_mode=ParseMode.HTML)
        await query.answer("Đã huỷ")
        return

    if not _restart_supported():
        await query.answer("Restart cần supervisor; không thể tiếp tục.", show_alert=True, cache_time=0)
        return
    await query.answer("Đang restart...")
    await query.message.edit_text(
        _reload_status_text("Restarting...", [], "Bot is restarting without reloading config."),
        reply_markup=None,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    await _save_pending_reload_status(query.message, caller_id, [])
    asyncio.create_task(_exit_after_reload(caller_id))
