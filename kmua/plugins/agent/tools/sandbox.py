"""Owner-only commands on the remote SSH sandbox; no local shell fallback."""

from __future__ import annotations

from pydantic_ai import RunContext

from kmua.config import app_config
from kmua.logger import logger

from .. import datatype
from . import sandbox_session


def _is_owner(ctx: RunContext[datatype.ContextDeps]) -> bool:
    from .control import _verified_owner

    return _verified_owner(ctx)


def _truncate(text: str) -> str:
    limit = max(500, app_config.agent_sandbox_output_max_chars)
    if len(text) > limit:
        return text[:limit] + f"\n...[truncated at {limit} chars]"
    return text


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
    elif result.backend == "instabox":
        where = f"Instabox SSH, {result.elapsed:.1f}s"
    else:
        where = f"VM mới, {result.elapsed:.1f}s"
    return f"$ {command}\n[exit {result.exit_status}] {where}\n\n{body}"


async def sandbox_exec(
    ctx: RunContext[datatype.ContextDeps], command: str
) -> str:
    """Run a shell command on the remote sandbox and return its output.

    On Instabox each call opens a new shell on the configured VM. Files can
    persist, but working directory and environment changes do not. If Instabox
    fails, the command is not retried on another host. On hypervm.sh each call
    normally starts a fresh VM. The result identifies the backend used.

    Args:
        command: Shell command to run, e.g. "ls -la /root && df -h".
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được chạy lệnh trên sandbox."
    if not command.strip():
        return "command không được để trống."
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
    if sandbox_session.uses_instabox():
        return "Instabox không dùng shell giữ phiên; cài đặt này chỉ áp dụng cho fallback của hypervm.sh."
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
