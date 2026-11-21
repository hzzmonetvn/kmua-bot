"""Persistent SSH sessions to the remote execution sandbox.

One long-lived shell per chat, so a multi-step task keeps its working directory
and environment between tool calls. The connection is opened lazily and dropped
when it goes stale; a fresh session is started automatically after a reset or a
transport failure.

This module only owns the transport. Command policy lives in ``tools/sandbox.py``
so the guard cannot be bypassed by reaching the session directly.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass, field

import asyncssh

from waku.config import app_config
from waku.logger import logger

_CONNECT_TIMEOUT = 20
_IDLE_DROP_SECONDS = 30 * 60
_MARKER = "__WAKU_EXEC_DONE__"


class SandboxUnavailable(RuntimeError):
    """The sandbox host is not configured or cannot be reached."""


class LocalTargetRefused(SandboxUnavailable):
    """The configured sandbox host points back at the machine running the bot."""


class _ShellClosed(Exception):
    """The session shell exited while a command was running."""


def _local_addresses() -> set[str]:
    addrs: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            addrs.add(sock.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addrs.add(info[4][0])
    except OSError:
        pass
    return addrs


def assert_remote_host(host: str) -> None:
    """Refuse a sandbox host that resolves back to this machine.

    The whole point of the sandbox is that commands never touch the host running
    the bot. A misconfigured ``agent_sandbox_host`` (``localhost``, the box's own
    LAN address, an alias pointing at it) would silently turn every call into
    local execution, so it fails closed instead of connecting.
    """
    if not host:
        raise LocalTargetRefused("agent_sandbox_host chưa được cấu hình.")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as e:
        raise LocalTargetRefused(f"Không phân giải được host sandbox {host!r}: {e}") from e
    local = _local_addresses()
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or str(ip) in local:
            raise LocalTargetRefused(
                f"agent_sandbox_host {host!r} trỏ về chính máy đang chạy bot ({ip}); "
                "từ chối chạy lệnh để không thực thi trên server này."
            )


@dataclass
class SandboxSession:
    chat_id: int
    conn: asyncssh.SSHClientConnection
    process: asyncssh.SSHClientProcess
    cwd: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)


_sessions: dict[int, SandboxSession] = {}
_sessions_lock = asyncio.Lock()


def _connect_kwargs() -> dict[str, object]:
    if not app_config.agent_sandbox_host:
        raise SandboxUnavailable("agent_sandbox_host chưa được cấu hình.")
    assert_remote_host(app_config.agent_sandbox_host)
    kwargs: dict[str, object] = {
        "host": app_config.agent_sandbox_host,
        "port": app_config.agent_sandbox_port,
        "username": app_config.agent_sandbox_user,
        "known_hosts": None,
        "connect_timeout": _CONNECT_TIMEOUT,
    }
    if app_config.agent_sandbox_key_path:
        kwargs["client_keys"] = [app_config.agent_sandbox_key_path]
        kwargs["password"] = app_config.agent_sandbox_password or None
    elif app_config.agent_sandbox_password:
        kwargs["password"] = app_config.agent_sandbox_password
    else:
        raise SandboxUnavailable(
            "agent_sandbox_password hoặc agent_sandbox_key_path phải được cấu hình."
        )
    return kwargs


async def _start_session(chat_id: int) -> SandboxSession:
    conn = await asyncssh.connect(**_connect_kwargs())
    cwd = app_config.agent_sandbox_workdir or "/root"
    # No PTY: with a pipe the shell does not echo what we type, so output is
    # exactly the command's own stdout/stderr.
    process = await conn.create_process(
        "bash --noprofile --norc",
        encoding="utf-8",
    )
    session = SandboxSession(chat_id=chat_id, conn=conn, process=process, cwd=cwd)
    await _prime_session(session)
    return session


async def _prime_session(session: SandboxSession) -> None:
    """Set the working directory and quiet the prompt."""
    session.process.stdin.write(
        f"cd {_quote(session.cwd)} 2>/dev/null || cd /; PS1=''; PS2=''; set +o history\n"
    )
    await session.process.stdin.drain()


def _quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _is_dead(session: SandboxSession) -> bool:
    if time.monotonic() - session.last_used > _IDLE_DROP_SECONDS:
        return True
    return session.process.stdout.at_eof() or session.conn.is_closed()


async def _close(session: SandboxSession) -> None:
    try:
        session.process.stdin.write("exit\n")
        await session.process.stdin.drain()
    except Exception:
        pass
    try:
        session.process.close()
    except Exception:
        pass
    try:
        session.conn.close()
        await session.conn.wait_closed()
    except Exception:
        pass


async def get_session(chat_id: int) -> SandboxSession:
    """Return a live session for this chat, creating one when needed."""
    async with _sessions_lock:
        session = _sessions.get(chat_id)
        if session is not None and _is_dead(session):
            logger.info(f"Sandbox session for chat {chat_id} is stale; reconnecting")
            await _close(session)
            session = None
            _sessions.pop(chat_id, None)
        if session is None:
            session = await _start_session(chat_id)
            _sessions[chat_id] = session
            logger.info(f"Opened sandbox session for chat {chat_id}")
        session.last_used = time.monotonic()
        return session


async def run_command(chat_id: int, command: str, timeout: int) -> tuple[int, str]:
    """Run one command in the chat's persistent session.

    Returns ``(exit_status, combined_output)``. The command is wrapped so its
    exit code and the resulting working directory come back on a private
    marker line, which keeps the session's cwd in sync for the next call.
    """
    session = await get_session(chat_id)
    async with session.lock:
        # Run in the session shell itself so `cd` and `export` persist for the
        # next call. A command that kills the shell (`exit`, `exec`) ends the
        # stream; that is reported back and the next call reconnects.
        wrapped = (
            f"{command}\n"
            f"__waku_rc=$?\n"
            f"printf '{_MARKER}%s:%s\\n' \"$__waku_rc\" \"$PWD\"\n"
        )
        session.process.stdin.write(wrapped)
        await session.process.stdin.drain()
        try:
            output = await asyncio.wait_for(
                _read_until_marker(session), timeout=timeout
            )
        except TimeoutError:
            await reset_session(chat_id)
            raise
        except _ShellClosed as e:
            await reset_session(chat_id)
            return -1, f"{e}\n(shell đã đóng; lệnh sau sẽ mở shell mới)"
        session.last_used = time.monotonic()

    status, _, tail = output.rpartition(_MARKER)
    code_str, _, new_cwd = tail.partition("\n")[0].partition(":")
    try:
        exit_status = int(code_str)
    except ValueError:
        exit_status = -1
    if new_cwd.strip():
        session.cwd = new_cwd.strip()
    return exit_status, status.rstrip("\n")


async def _read_until_marker(session: SandboxSession) -> str:
    chunks: list[str] = []
    while True:
        line = await session.process.stdout.readline()
        if not line:
            raise _ShellClosed("Shell đóng giữa lúc chạy lệnh.")
        if line.startswith(_MARKER):
            chunks.append(line)
            return "".join(chunks)
        chunks.append(line)


async def reset_session(chat_id: int) -> None:
    """Drop the chat's session so the next call starts a fresh shell."""
    async with _sessions_lock:
        session = _sessions.pop(chat_id, None)
    if session is not None:
        await _close(session)
        logger.info(f"Closed sandbox session for chat {chat_id}")


async def close_all_sessions() -> None:
    async with _sessions_lock:
        sessions = list(_sessions.values())
        _sessions.clear()
    for session in sessions:
        await _close(session)


__all__ = [
    "SandboxSession",
    "SandboxUnavailable",
    "close_all_sessions",
    "get_session",
    "reset_session",
    "run_command",
]
