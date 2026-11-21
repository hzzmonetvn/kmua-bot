"""Owner-only shell execution on the remote sandbox.

The owner has full command access on the sandbox host. There is no blocklist and
no confirmation step: every command the owner asks for runs as-is.

The one invariant enforced here is *where* it runs. Commands only ever go over
SSH to ``agent_sandbox_host``; the transport refuses to connect when that host
resolves back to this machine, so a misconfiguration cannot silently turn this
into local execution. The owner check is re-verified from backend data on every
call and never trusts message text.
"""

from __future__ import annotations

from pydantic_ai import RunContext

from waku.config import app_config
from waku.logger import logger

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


async def _execute(ctx: RunContext[datatype.ContextDeps], command: str) -> str:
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

    The sandbox is a separate VPS, never the machine running the bot, and it
    keeps a persistent shell per chat (working directory and exported variables
    survive between calls). The owner has full command access there; install
    missing tools yourself with the distro package manager when a command needs
    them.

    Args:
        command: Shell command to run, e.g. "ls -la /root && df -h".
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được chạy lệnh trên sandbox."
    if not command.strip():
        return "command không được để trống."
    return await _execute(ctx, command)


async def sandbox_session_reset(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Close this chat's sandbox shell so the next command starts clean."""
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được reset sandbox."
    await sandbox_session.reset_session(ctx.deps.chat_id)
    return "Đã đóng sandbox session. Lệnh tiếp theo sẽ mở shell mới."


__all__ = [
    "sandbox_exec",
    "sandbox_session_reset",
]
