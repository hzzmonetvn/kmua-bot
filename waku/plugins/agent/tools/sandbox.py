"""Owner-only shell execution on the remote sandbox.

Two gates, in this order, before anything touches the network:

1. ``_classify`` — a hard blocklist refuses destructive commands outright, and a
   confirmation list routes risky-but-legitimate commands through an owner-only
   inline button. Classification reads the *parsed* command text, never the
   model's description of it.
2. ``_verified_owner`` — the sender is re-checked from backend data on every
   call and again when the confirmation button is pressed.

The model is never trusted to police itself: prompt text can be injected from
group chat, so the checks live here in Python.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import pyrogram
from pydantic_ai import ModelRetry, RunContext
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from waku.config import app_config
from waku.logger import logger

from .. import datatype
from . import sandbox_session

_CONFIRM_CALLBACK_PREFIX = "sbx"
_CONFIRM_TTL_SECONDS = 300

# Refused unconditionally. These either destroy the host or erase the audit trail.
_BLOCKED_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\s+(-[a-zA-Z]*\s+)*-?[rRfF]{1,}[a-zA-Z]*\s+(/|/\*|\$HOME|~)(\s|$)", "xoá toàn bộ gốc"),
    (r"\bmkfs(\.\w+)?\b", "định dạng filesystem"),
    (r"\bdd\b[^\n]*\bof=/dev/(sd|nvme|vd|xvd|hd)", "ghi trực tiếp lên block device"),
    (r":\s*\(\s*\)\s*\{.*\|\s*:\s*&\s*\}", "fork bomb"),
    (r"\b(shutdown|poweroff|halt|reboot)\b", "tắt/khởi động lại máy"),
    (r"\binit\s+[06]\b", "chuyển runlevel"),
    (r">\s*/dev/(sd|nvme|vd|xvd)", "ghi đè block device"),
    (r"\bchmod\s+-R\s+777\s+/(\s|$)", "mở quyền toàn hệ thống"),
    (r"\bmv\s+(/|/\*)\s", "di chuyển thư mục gốc"),
    (r"\b(curl|wget)\b[^\n]*\|\s*(ba|z|k|d)?sh\b", "pipe download thẳng vào shell"),
    (r"\bhistory\s+-c\b", "xoá lịch sử lệnh"),
    (r">>?\s*/etc/(passwd|shadow|sudoers)", "ghi đè file tài khoản hệ thống"),
)

# Allowed only after the owner presses the confirmation button.
_CONFIRM_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\b", "xoá file"),
    (r"\b(pacman|apt|apt-get|yum|dnf|apk|zypper)\b[^\n]*\s(-S|-Syu|-Syyu|-y|install|remove|upgrade|update)\b", "cài/gỡ gói hệ thống"),
    (r"\bsystemctl\b", "điều khiển service"),
    (r"\bdocker\b", "thao tác docker"),
    (r"\b(useradd|userdel|usermod|groupadd|passwd|chpasswd)\b", "thay đổi tài khoản"),
    (r"\bcrontab\b", "sửa cron"),
    (r"\b(iptables|nft|ufw|firewall-cmd)\b", "sửa firewall"),
    (r"\b(mount|umount|swapon|swapoff)\b", "mount/swap"),
    (r"\bgit\s+(push|reset\s+--hard|clean\s+-[a-z]*f)", "thao tác git phá huỷ"),
    (r"\bkill(all)?\b", "kill tiến trình"),
    (r"\btruncate\b", "cắt ngắn file"),
    (r"\btee\b[^\n]*\s/(etc|usr|boot)/", "ghi vào thư mục hệ thống"),
)

_SECRET_ENV_HINT = re.compile(r"\b(printenv|env)\b", re.IGNORECASE)


@dataclass
class _Pending:
    command: str
    chat_id: int
    message_id: int
    owner_id: int
    created: float


_pending: dict[str, _Pending] = {}


def _owner_ids() -> set[int]:
    return set(app_config.owners or [])


def _is_owner(ctx: RunContext[datatype.ContextDeps]) -> bool:
    from .control import _verified_owner

    return _verified_owner(ctx)


def classify(command: str) -> tuple[str, str]:
    """Return ``("block"|"confirm"|"allow", reason)`` for a command string.

    The check runs on the raw text and on a normalised copy, so quoting tricks
    like ``r''m`` or doubled spaces do not slip past the patterns.
    """
    text = command.replace("\n", " ; ")
    normalised = re.sub(r"\s+", " ", text)
    candidates = {text, normalised, re.sub(r"['\"\\]", "", normalised)}

    blocked = list(_BLOCKED_PATTERNS)
    for raw in app_config.agent_sandbox_blocked_patterns or []:
        blocked.append((re.escape(raw), f"pattern cấu hình: {raw}"))

    for pattern, reason in blocked:
        for candidate in candidates:
            if re.search(pattern, candidate):
                return "block", reason

    confirm = list(_CONFIRM_PATTERNS)
    for raw in app_config.agent_sandbox_confirm_patterns or []:
        confirm.append((re.escape(raw), f"pattern cấu hình: {raw}"))

    for pattern, reason in confirm:
        for candidate in candidates:
            if re.search(pattern, candidate):
                return "confirm", reason

    return "allow", ""


def _truncate(text: str) -> str:
    limit = max(500, app_config.agent_sandbox_output_max_chars)
    if len(text) > limit:
        return text[:limit] + f"\n...[truncated at {limit} chars]"
    return text


def _token(command: str) -> str:
    return f"{int(time.time() * 1000):x}{abs(hash(command)) & 0xFFFF:04x}"


def _prune_pending() -> None:
    now = time.monotonic()
    for key, item in list(_pending.items()):
        if item.created + _CONFIRM_TTL_SECONDS <= now:
            _pending.pop(key, None)


async def _ask_confirmation(
    ctx: RunContext[datatype.ContextDeps], command: str, reason: str
) -> str:
    message = ctx.deps.message
    if message is None or message.id is None:
        raise ModelRetry("Không có tin nhắn để gắn nút xác nhận.")
    _prune_pending()
    token = _token(command)
    _pending[token] = _Pending(
        command=command,
        chat_id=ctx.deps.chat_id,
        message_id=message.id,
        owner_id=ctx.deps.user_id,
        created=time.monotonic(),
    )
    preview = command if len(command) <= 900 else command[:900] + "…"
    # Send to the owner's private chat: the callback only accepts confirmations
    # there, and the command preview must not be shown to a group.
    await ctx.deps.client.send_message(
        ctx.deps.user_id,
        f"<b>⚠️ Cần owner xác nhận</b>\n"
        f"<b>Lý do:</b> {reason}\n\n"
        f"<pre>{_html(preview)}</pre>",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Chạy", callback_data=f"{_CONFIRM_CALLBACK_PREFIX}:ok:{token}"
                    ),
                    InlineKeyboardButton(
                        "❌ Huỷ", callback_data=f"{_CONFIRM_CALLBACK_PREFIX}:no:{token}"
                    ),
                ]
            ]
        ),
        parse_mode=ParseMode.HTML,
    )
    return (
        f"Lệnh cần xác nhận vì: {reason}. "
        "Đã gửi nút xác nhận vào chat riêng của owner, kèm toàn bộ output sau khi chạy. "
        "Lệnh CHƯA được chạy. Đừng nói với người dùng là lệnh đã chạy xong."
    )


def _html(text: str) -> str:
    import html as _h

    return _h.escape(text)


async def _execute(
    ctx: RunContext[datatype.ContextDeps], command: str
) -> str:
    timeout = max(5, app_config.agent_sandbox_timeout)
    try:
        exit_status, output = await sandbox_session.run_command(
            ctx.deps.chat_id, command, timeout
        )
    except TimeoutError:
        return (
            f"Lệnh vượt quá {timeout}s nên đã bị dừng và session được reset. "
            "Chia nhỏ lệnh hoặc chạy nền rồi kiểm tra lại."
        )
    except sandbox_session.SandboxUnavailable as e:
        return f"Sandbox không khả dụng: {e}"
    except Exception as e:
        logger.error(f"sandbox_exec transport error: {e.__class__.__name__}: {e}")
        await sandbox_session.reset_session(ctx.deps.chat_id)
        return f"Lỗi kết nối sandbox.\n{e.__class__.__name__}: {e}"

    session = await sandbox_session.get_session(ctx.deps.chat_id)
    body = _truncate(output) if output.strip() else "(không có output)"
    return f"$ {command}\n[exit {exit_status}] cwd={session.cwd}\n\n{body}"


async def sandbox_exec(
    ctx: RunContext[datatype.ContextDeps], command: str
) -> str:
    """Run a shell command on the owner's remote sandbox and return its output.

    The sandbox is a separate throwaway VPS, not the machine running the bot, and
    it keeps a persistent shell per chat (working directory and exported
    variables survive between calls). Install missing tools yourself with the
    distro package manager when a command needs them.

    Destructive commands are refused. Risky commands are held until the owner
    presses a confirmation button, so a command that reports "awaiting
    confirmation" has NOT run yet.

    Args:
        command: Shell command to run, e.g. "ls -la /root && df -h".
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được chạy lệnh trên sandbox."
    if not command.strip():
        return "command không được để trống."

    verdict, reason = classify(command)
    if verdict == "block":
        logger.warning(
            f"Blocked sandbox command from owner {ctx.deps.user_id} in chat {ctx.deps.chat_id}: {reason}"
        )
        return f"Từ chối: lệnh khớp nhóm bị chặn ({reason}). Không thực thi."
    if verdict == "confirm":
        return await _ask_confirmation(ctx, command, reason)

    return await _execute(ctx, command)


async def sandbox_session_reset(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Close this chat's sandbox shell so the next command starts clean."""
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được reset sandbox."
    await sandbox_session.reset_session(ctx.deps.chat_id)
    return "Đã đóng sandbox session. Lệnh tiếp theo sẽ mở shell mới."


async def run_confirmed(
    client: pyrogram.Client, token: str, owner_id: int
) -> tuple[bool, str]:
    """Run a command the owner just approved. Returns ``(ran, message)``."""
    _prune_pending()
    item = _pending.pop(token, None)
    if item is None:
        return False, "Yêu cầu đã hết hạn hoặc không tồn tại."
    if item.owner_id != owner_id or owner_id not in _owner_ids():
        return False, "Chỉ owner đã yêu cầu mới được xác nhận lệnh này."
    verdict, reason = classify(item.command)
    if verdict == "block":
        return False, f"Lệnh khớp nhóm bị chặn ({reason}); không thực thi."
    try:
        exit_status, output = await sandbox_session.run_command(
            item.chat_id, item.command, max(5, app_config.agent_sandbox_timeout)
        )
    except Exception as e:
        await sandbox_session.reset_session(item.chat_id)
        return False, f"{e.__class__.__name__}: {e}"
    body = _truncate(output) if output.strip() else "(không có output)"
    return True, f"$ {item.command}\n[exit {exit_status}]\n\n{body}"


def pop_cancel(token: str, owner_id: int) -> bool:
    """Drop a pending command when the owner cancels it."""
    _prune_pending()
    item = _pending.get(token)
    if item is None or item.owner_id != owner_id:
        return False
    _pending.pop(token, None)
    return True


@pyrogram.Client.on_callback_query(
    pyrogram.filters.regex(rf"^{_CONFIRM_CALLBACK_PREFIX}:(ok|no):[0-9a-f]+$"),
    group=0,
)
async def sandbox_confirm_callback(
    client: pyrogram.Client, query: pyrogram.types.CallbackQuery
) -> None:
    if query.message is None or query.data is None or query.from_user is None:
        return
    _, action, token = str(query.data).split(":")
    owner_id = query.from_user.id
    if owner_id not in _owner_ids() or query.from_user.is_bot:
        await query.answer("Chỉ owner mới xác nhận được.", show_alert=True, cache_time=0)
        return
    if query.message.chat.id != owner_id:
        await query.answer("Nút này chỉ dùng trong chat riêng với owner.", show_alert=True, cache_time=0)
        return

    if action == "no":
        cancelled = pop_cancel(token, owner_id)
        await query.answer("Đã huỷ" if cancelled else "Đã hết hạn")
        await query.message.edit_text(
            "<b>❌ Sandbox</b>\n\n<i>Owner đã huỷ lệnh.</i>",
            reply_markup=None,
            parse_mode=ParseMode.HTML,
        )
        return

    await query.answer("Đang chạy...")
    ran, text = await run_confirmed(client, token, owner_id)
    header = "<b>✅ Sandbox</b>" if ran else "<b>❌ Sandbox</b>"
    body = _html(text if len(text) <= 3500 else text[:3500] + "…")
    await query.message.edit_text(
        f"{header}\n\n<pre>{body}</pre>",
        reply_markup=None,
        parse_mode=ParseMode.HTML,
    )


__all__ = [
    "sandbox_exec",
    "sandbox_session_reset",
    "classify",
    "run_confirmed",
    "pop_cancel",
]
