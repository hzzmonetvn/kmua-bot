"""Owner-only shell execution on a disposable hypervm.sh VM.

The owner has full command access on the VM. There is no blocklist and no
confirmation step: every command the owner asks for runs as-is.

The one invariant enforced here is *where* it runs. Commands only ever go over
SSH to ``agent_sandbox_host``, and the transport refuses to connect when that
host resolves back to this machine, so a misconfiguration cannot silently turn
this into local execution.

Because each call boots a new VM (and the boot takes a few seconds), the owner
gets a "đang khởi tạo VM" notice first, which is then replaced by the result.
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
    return (
        f"$ {command}\n[exit {result.exit_status}] VM mới, {result.elapsed:.1f}s\n\n{body}"
    )


async def sandbox_exec(
    ctx: RunContext[datatype.ContextDeps], command: str
) -> str:
    """Run a shell command on a fresh disposable VM and return its output.

    Each call boots a new Ubuntu VM on hypervm.sh; nothing carries over from a
    previous call, so put multi-step work in one command with ``&&`` or a
    heredoc. The VM is root, has git/curl/wget/jq/ripgrep/rsync/zip/unzip and
    internet access, and lives at most 10 minutes. Install anything else with
    ``apt-get``. The owner has full command access; use it for inspection and
    for reading downloaded files.

    Args:
        command: Shell command to run, e.g. "ls -la /root && df -h".
    """
    if not _is_owner(ctx):
        return "Chỉ owner của bot mới được chạy lệnh trên sandbox."
    if not command.strip():
        return "command không được để trống."
    await _notify_booting(ctx)
    return await _run(ctx, command)


__all__ = [
    "sandbox_exec",
]
