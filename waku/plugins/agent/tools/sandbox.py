"""Owner-only shell execution on a remote sandbox.

The owner has full command access. There is no blocklist and no confirmation
step: every command the owner asks for runs as-is.

Two backends, tried in order: hypervm.sh (a fresh disposable VM per call, killed
by the platform after 10 minutes) and an optional fallback host where a shell is
kept open between calls and closed after a configurable idle period.

The one invariant enforced here is *where* it runs. Commands only ever go over
SSH to a configured sandbox host, and the transport refuses to connect when that
host resolves back to this machine, so a misconfiguration cannot silently turn
this into local execution.

Because booting a VM takes a few seconds, the owner gets a "đang khởi tạo VM"
notice first, which is then replaced by the result.
"""

from __future__ import annotations

from pydantic_ai import RunContext

from waku.config import app_config
from waku.logger import logger

from .. import datatype
from . import sandbox_session

_BOOTING_NOTICE = "🖥️ Đang khởi tạo VM, vui lòng chờ..."


def _is_owner(ctx: RunContext[datatype.ContextDeps]) -> bool:
    from .control import _verified_owner

    return _verified_owner(ctx)


def _truncate(text: str) -> str:
    limit = max(500, app_config.agent_sandbox_output_max_chars)
    if len(text) > limit:
        return text[:limit] + f"\n...[truncated at {limit} chars]"
    return text


async def _notify_booting(ctx: RunContext[datatype.ContextDeps]) -> None:
    """Tell the owner a VM is being created, without failing the turn if it cannot."""
    message = ctx.deps.message
    if message is None or not getattr(message, "id", None):
        return
    try:
        await ctx.deps.client.send_message(ctx.deps.chat_id, _BOOTING_NOTICE)
    except Exception as e:
        logger.debug(f"Could not send VM booting notice: {e.__class__.__name__}: {e}")


async def _run(ctx: RunContext[datatype.ContextDeps], command: str) -> str:
    timeout = app_config.agent_sandbox_timeout
    try:
        result = await sandbox_session.run_command(command, timeout)
    except TimeoutError as e:
        return f"Lệnh bị dừng: {e}"
    except sandbox_session.VmBusy as e:
        return f"VM đang bận: {e}"
    except sandbox_session.SandboxUnavailable as e:
        return f"Sandbox không khả dụng: {e}"
    except Exception as e:
        logger.error(f"sandbox_exec transport error: {e.__class__.__name__}: {e}")
        return f"Lỗi kết nối sandbox.\n{e.__class__.__name__}: {e}"

    body = _truncate(result.output) if result.output.strip() else "(không có output)"
    if result.backend == "fallback":
        where = f"server dự phòng (shell giữ {sandbox_session.idle_minutes()} phút), {result.elapsed:.1f}s"
    else:
        where = f"VM mới, {result.elapsed:.1f}s"
    return f"$ {command}\n[exit {result.exit_status}] {where}\n\n{body}"


async def sandbox_exec(
    ctx: RunContext[datatype.ContextDeps], command: str
) -> str:
    """Run a shell command on the remote sandbox and return its output.

    The primary backend is hypervm.sh: each call boots a fresh Ubuntu VM, nothing
    carries over, and the VM lives at most 10 minutes, so put multi-step work in
    one command with ``&&`` or a heredoc. When hypervm.sh is busy or unreachable
    and a fallback host is configured, the command runs there instead on a shell
    kept open between calls (closed after the configured idle period), so state
    such as downloaded files and installed packages does persist in that case.
    The reply names which backend ran it. Both are root with internet access;
    install anything missing with the system package manager.

    Args:
        command: Shell command to run, e.g. "ls -la /root && df -h".
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được chạy lệnh trên sandbox."
    if not command.strip():
        return "command không được để trống."
    await _notify_booting(ctx)
    return await _run(ctx, command)


async def sandbox_keepalive(
    ctx: RunContext[datatype.ContextDeps], minutes: int = 0
) -> str:
    """Show or change how long the fallback sandbox shell stays alive.

    hypervm.sh kills its VM after 10 minutes and cannot be configured, so this
    only affects the fallback host. The window counts from the last command and
    defaults to 60 minutes.

    Args:
        minutes: Idle minutes to keep the shell after the last use. Use 0 to
            show the current setting, or -1 to reset it to the configured default.
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được đổi cấu hình sandbox."
    if minutes == 0:
        info = sandbox_session.status()
        return (
            f"Giữ shell dự phòng: {info['idle_minutes']} phút sau lần dùng cuối"
            f"{' (override)' if info['idle_overridden'] else ' (mặc định)'}.\n"
            f"Shell hiện tại: {'đang mở' if info['shell_open'] else 'chưa mở'}.\n"
            "Dùng minutes=-1 để trả về mặc định."
        )
    if minutes < 0:
        value = sandbox_session.reset_idle_minutes()
        return f"Đã trả thời gian giữ shell về mặc định: {value} phút."
    value = sandbox_session.set_idle_minutes(minutes)
    return f"Từ giờ shell dự phòng được giữ {value} phút kể từ lần dùng cuối."


__all__ = [
    "sandbox_exec",
    "sandbox_keepalive",
]
