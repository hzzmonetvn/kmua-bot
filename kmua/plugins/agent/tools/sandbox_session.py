"""SSH execution for owner tools and the isolated HyperVM file reader.

Instabox runs each script in a new SSH session on the same VM, without
falling back to any other machine. The legacy hypervm.sh configuration has
its own two backends, tried in order:

1. **hypervm.sh** (primary). Each connection boots a fresh Firecracker microVM
   that is killed when the connection closes, and the platform kills it after
   10 minutes regardless. Measured: a shell held open died at 638 s. So there is
   nothing to keep alive here; every call is one shot.
2. **A fallback SSH host** (optional). A normal machine where a shell process can
   be kept open between calls, so working state survives. The shell is closed
   after ``agent_sandbox_idle_minutes`` of no use, counted from the last call.

The guard that commands never run on the bot's own machine lives here: every
target is resolved and refused when it points back at this host.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass, field

import asyncssh

from kmua.config import app_config
from kmua.logger import logger

_CONNECT_TIMEOUT = 20
_VM_MAX_SECONDS = 600
_SHELL_READY_TIMEOUT = 15


class SandboxUnavailable(RuntimeError):
    """The sandbox host is not configured or cannot be reached."""


class LocalTargetRefused(SandboxUnavailable):
    """The configured sandbox host points back at the machine running the bot."""


class VmBusy(SandboxUnavailable):
    """Another VM is already running for this network."""


@dataclass
class SandboxResult:
    exit_status: int
    output: str
    elapsed: float
    backend: str = "hypervm"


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
    the bot. A misconfigured host (``localhost``, the box's own LAN address, an
    alias pointing at it) would silently turn every call into local execution,
    so it fails closed instead of connecting.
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


def _kwargs_for(host: str, port: int, user: str, password: str, key_path: str) -> dict[str, object]:
    if not host:
        raise SandboxUnavailable("host sandbox chưa được cấu hình.")
    assert_remote_host(host)
    kwargs: dict[str, object] = {
        "host": host,
        "port": port,
        "username": user,
        "known_hosts": None,
        "connect_timeout": _CONNECT_TIMEOUT,
    }
    if key_path:
        kwargs["client_keys"] = [key_path]
        if password:
            kwargs["password"] = password
    elif password:
        kwargs["password"] = password
    # Otherwise fall back to the SSH agent and ~/.ssh defaults, which is what
    # hypervm.sh expects: it accepts any key and only needs one to identify you.
    return kwargs


def uses_instabox() -> bool:
    return app_config.agent_sandbox_host.lower().rstrip(".") == "ssh.instabox.sh"


class _PinnedHost(asyncssh.SSHClient):
    def __init__(self, fingerprint: str):
        self.fingerprint = fingerprint

    def validate_host_public_key(self, host, addr, port, key):
        return key.get_fingerprint() == self.fingerprint


# AsyncSSH includes the SSH username in its authentication logs. For Instabox
# that username is a bearer credential, including at INFO level.
_INSTABOX_TOKEN = re.compile(r"ibssh_[A-Za-z0-9_-]+", re.IGNORECASE)


def _redact_instabox_log(record: logging.LogRecord) -> bool:
    if record.name.startswith("asyncssh"):
        message = record.getMessage()
        if _INSTABOX_TOKEN.search(message):
            record.msg = _INSTABOX_TOKEN.sub("[Instabox token]", message)
            record.args = ()
    return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(_redact_instabox_log)


def _instabox_kwargs() -> dict[str, object]:
    fingerprint = app_config.agent_sandbox_host_key_fingerprint.strip()
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        raise SandboxUnavailable("Instabox cần agent_sandbox_host_key_fingerprint hợp lệ (SHA256:…).")
    token = app_config.agent_sandbox_instabox_token.strip()
    if not _INSTABOX_TOKEN.fullmatch(token):
        raise SandboxUnavailable("Instabox cần agent_sandbox_instabox_token (phần trước @).")
    kwargs = _kwargs_for("ssh.instabox.sh", app_config.agent_sandbox_port, token, "", "")
    kwargs.update(
        known_hosts=b"# Verify only the pinned key via client_factory\n",
        client_factory=lambda: _PinnedHost(fingerprint),
        server_host_key_algs=["ssh-ed25519"],
        client_keys=None,
        agent_forwarding=False,
        config=None,
    )
    return kwargs


def _primary_kwargs(toolchains: str = "") -> dict[str, object]:
    user = app_config.agent_sandbox_user or "new"
    if toolchains:
        user = f"{user}+{toolchains}"
    return _kwargs_for(
        app_config.agent_sandbox_host,
        app_config.agent_sandbox_port,
        user,
        app_config.agent_sandbox_password,
        app_config.agent_sandbox_key_path,
    )


def _fallback_kwargs() -> dict[str, object]:
    return _kwargs_for(
        app_config.agent_sandbox_fallback_host,
        app_config.agent_sandbox_fallback_port,
        app_config.agent_sandbox_fallback_user or "root",
        app_config.agent_sandbox_fallback_password,
        app_config.agent_sandbox_fallback_key_path,
    )


@dataclass
class _VmSlot:
    """Serialises access: hypervm.sh runs one VM per network at a time."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    busy_since: float | None = None


_slot = _VmSlot()


def _vm_timeout(requested: int) -> int:
    """Clamp a requested timeout to the VM's own 10-minute ceiling."""
    return max(5, min(requested, _VM_MAX_SECONDS))


def _explain_refusal(stderr: str) -> str | None:
    """Turn hypervm.sh's refusal line into an actionable message.

    hypervm.sh prints its reason before ssh's ``Permission denied``. Passing that
    through beats reporting a bare auth failure.
    """
    for line in stderr.splitlines():
        low = line.lower()
        if "toolchain" in low or "already runs a vm" in low or "being built" in low:
            return line.strip()
    return None


async def _run_one_shot(
    script: str, timeout: int, kwargs: dict[str, object], backend: str
) -> SandboxResult:
    started = time.monotonic()
    conn = await asyncssh.connect(**kwargs)
    try:
        process = await conn.create_process("sh -s", encoding="utf-8", term_type=None)
        try:
            async with asyncio.timeout(timeout if timeout > 0 else None):
                process.stdin.write(script)
                await process.stdin.drain()
                process.stdin.write_eof()
                stdout, stderr = await process.communicate()
        except (asyncio.CancelledError, TimeoutError) as exc:
            try:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait_closed(), 3)
                except TimeoutError:
                    process.kill()
                    await asyncio.wait_for(process.wait_closed(), 2)
            except (OSError, asyncssh.Error, TimeoutError) as stop_error:
                logger.warning(f"Could not confirm remote SSH process stopped: {type(stop_error).__name__}")
            if isinstance(exc, TimeoutError):
                raise TimeoutError(f"Lệnh SSH vượt quá {timeout}s; đã yêu cầu dừng.") from None
            raise
    finally:
        conn.close()
        await conn.wait_closed()

    output = (stdout or "") + (stderr or "")
    exit_status = process.exit_status if process.exit_status is not None else -1
    if exit_status != 0:
        refusal = _explain_refusal(stderr or "")
        if refusal:
            output = f"{output}\n[hypervm.sh] {refusal}"
    elapsed = time.monotonic() - started
    logger.info(
        f"{backend} run finished in {elapsed:.1f}s "
        f"(exit {exit_status}, {len(output)} chars)"
    )
    return SandboxResult(
        exit_status=exit_status, output=output, elapsed=elapsed, backend=backend
    )


def hypervm_file_reader_enabled() -> bool:
    return bool(re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", app_config.agent_hypervm_host_key_fingerprint))


async def run_hypervm_file_script(script: str, timeout: int) -> SandboxResult:
    if not hypervm_file_reader_enabled():
        raise SandboxUnavailable("Chưa xác minh host key SSH của hypervm.sh.")
    # Dedicated disposable VM and identity; never inherit the owner's SSH config.
    fingerprint = app_config.agent_hypervm_host_key_fingerprint
    kwargs = _kwargs_for("hypervm.sh", 22, "new", "", "")
    kwargs.update(
        known_hosts=b"# Verify only the pinned key via client_factory\n",
        client_factory=lambda: _PinnedHost(fingerprint),
        server_host_key_algs=["ssh-ed25519"],
        client_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        agent_path=None,
        agent_forwarding=False,
        config=None,
    )
    timeout = min(timeout, 120) if timeout > 0 else 120
    return await _run_primary(script, timeout, kwargs)


async def _run_primary(script: str, timeout: int, kwargs: dict[str, object]) -> SandboxResult:
    effective = _vm_timeout(timeout)

    if _slot.lock.locked():
        waited = time.monotonic() - (_slot.busy_since or time.monotonic())
        if waited > effective:
            raise VmBusy(
                "Một VM khác đang chạy trên cùng network. hypervm.sh chỉ cho một VM "
                "tại một thời điểm, nên lần gọi này bị bỏ qua thay vì xếp hàng."
            )

    async with _slot.lock:
        _slot.busy_since = time.monotonic()
        try:
            return await _run_one_shot(script, effective, kwargs, "hypervm")
        except asyncssh.PermissionDenied as e:
            raise VmBusy(
                "hypervm.sh từ chối mở VM: có thể đang build toolchain hoặc network "
                f"đã có VM khác. Thử lại sau ít giây.\n{e}"
            ) from e
        finally:
            _slot.busy_since = None


@dataclass
class _Shell:
    """A shell kept open on the fallback host between calls."""

    conn: asyncssh.SSHClientConnection
    process: asyncssh.SSHClientProcess
    last_used: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_shell: _Shell | None = None
_shell_lock = asyncio.Lock()


def _idle_seconds() -> int:
    return max(60, idle_minutes() * 60)


# Runtime override for the idle window, set by /sandbox or the agent tool.
# settings.toml is the persistent value; this only lasts until restart.
_idle_minutes_override: int | None = None


def idle_minutes() -> int:
    """Idle minutes before the fallback shell closes, from last use."""
    if _idle_minutes_override is not None:
        return _idle_minutes_override
    return max(1, app_config.agent_sandbox_idle_minutes)


def set_idle_minutes(minutes: int) -> int:
    """Override the idle window at runtime and return the value now in effect."""
    global _idle_minutes_override
    if minutes < 1:
        raise ValueError("idle minutes phải >= 1")
    _idle_minutes_override = minutes
    logger.info(f"Fallback shell idle window set to {minutes} minutes.")
    return minutes


def reset_idle_minutes() -> int:
    """Drop the runtime override and return the configured value."""
    global _idle_minutes_override
    _idle_minutes_override = None
    return idle_minutes()


def status() -> dict[str, object]:
    """Describe the sandbox backends and the live fallback shell."""
    shell = _shell
    return {
        "primary_host": app_config.agent_sandbox_host,
        "primary_user": "SSH token" if uses_instabox() else app_config.agent_sandbox_user,
        "fallback_host": app_config.agent_sandbox_fallback_host,
        "fallback_user": app_config.agent_sandbox_fallback_user,
        "idle_minutes": idle_minutes(),
        "idle_overridden": _idle_minutes_override is not None,
        "shell_open": shell is not None and not shell.conn.is_closed(),
        "shell_idle_seconds": (
            int(time.monotonic() - shell.last_used)
            if shell is not None and not shell.conn.is_closed()
            else None
        ),
    }


async def _close_shell() -> None:
    global _shell
    shell, _shell = _shell, None
    if shell is None:
        return
    try:
        shell.process.stdin.write("exit\n")
        await shell.process.stdin.drain()
    except Exception:
        pass
    try:
        shell.conn.close()
        await shell.conn.wait_closed()
    except Exception:
        pass
    logger.info("Closed idle fallback shell.")


async def _open_shell() -> _Shell:
    global _shell
    conn = await asyncssh.connect(**_fallback_kwargs())
    process = await conn.create_process("sh", encoding="utf-8", term_type=None)
    # Merge stderr into stdout so nothing is lost, and make the shell report
    # each command's exit code against a unique end marker.
    process.stdin.write(
        "PS1=''; exec 2>&1; set -o pipefail 2>/dev/null || true; printf 'READY\\n'\n"
    )
    await process.stdin.drain()
    try:
        line = await asyncio.wait_for(process.stdout.readline(), _SHELL_READY_TIMEOUT)
    except TimeoutError:
        conn.close()
        raise SandboxUnavailable(
            "Fallback shell không phản hồi sau khi kết nối."
        ) from None
    if line.strip() != "READY":
        conn.close()
        raise SandboxUnavailable(
            f"Fallback shell trả về dữ liệu bất thường: {line.strip()!r}"
        )
    _shell = _Shell(conn=conn, process=process, last_used=time.monotonic())
    logger.info("Opened persistent fallback shell.")
    return _shell


async def _run_fallback(script: str, timeout: int) -> SandboxResult:
    started = time.monotonic()
    async with _shell_lock:
        shell = _shell
        if shell is not None and (
            shell.conn.is_closed() or time.monotonic() - shell.last_used > _idle_seconds()
        ):
            await _close_shell()
            shell = None
        if shell is None:
            shell = await _open_shell()

        marker = f"__WAKU_DONE_{time.monotonic_ns()}__"
        async with shell.lock:
            try:
                shell.process.stdin.write(f"{script}\n")
                shell.process.stdin.write(f"echo \"{marker}:$?\"\n")
                await shell.process.stdin.drain()
            except asyncio.CancelledError:
                shell.conn.close()
                await _close_shell()
                raise
            except (ConnectionError, OSError) as e:
                await _close_shell()
                raise SandboxUnavailable(
                    f"Fallback shell đã đóng khi gửi lệnh: {e.__class__.__name__}: {e}"
                ) from e

            chunks: list[str] = []
            exit_status = -1
            try:
                while True:
                    line = await asyncio.wait_for(
                        shell.process.stdout.readline(), timeout
                    )
                    if not line:
                        await _close_shell()
                        raise SandboxUnavailable(
                            "Fallback shell đóng giữa chừng, không có kết quả."
                        )
                    # The marker can land on the same line as unterminated
                    # output, so split around it rather than matching the line.
                    if marker in line:
                        before, _, code = line.partition(marker + ":")
                        if before:
                            chunks.append(before)
                        exit_status = int(code.strip())
                        break
                    chunks.append(line)
            except asyncio.CancelledError:
                shell.conn.close()
                await _close_shell()
                raise
            except TimeoutError:
                await _close_shell()
                raise TimeoutError(
                    f"Lệnh vượt quá {timeout}s trên fallback shell nên shell đã bị đóng."
                ) from None
            finally:
                shell.last_used = time.monotonic()

    output = "".join(chunks)
    elapsed = time.monotonic() - started
    logger.info(
        f"fallback run finished in {elapsed:.1f}s (exit {exit_status}, {len(output)} chars)"
    )
    return SandboxResult(
        exit_status=exit_status, output=output, elapsed=elapsed, backend="fallback"
    )


def _fallback_configured() -> bool:
    return bool(app_config.agent_sandbox_fallback_host)


async def run_script(
    script: str,
    timeout: int = 120,
    *,
    toolchains: str = "",
) -> SandboxResult:
    """Run a shell script on the sandbox and return its exit status and output.

    Instabox uses its pinned SSH endpoint only. With hypervm.sh, a configured
    fallback host can be used when the primary backend is unavailable.
    """
    if not script.strip():
        raise SandboxUnavailable("script không được để trống.")

    if uses_instabox():
        try:
            return await _run_one_shot(script, timeout, _instabox_kwargs(), "instabox")
        except asyncssh.HostKeyNotVerifiable:
            raise SandboxUnavailable("Host key Instabox không khớp fingerprint đã ghim; lệnh chưa chạy.") from None
        except (asyncssh.Error, OSError) as exc:
            detail = _INSTABOX_TOKEN.sub("[Instabox token]", str(exc))
            raise SandboxUnavailable(f"Instabox SSH: {type(exc).__name__}: {detail}") from None

    primary_error: Exception | None = None
    try:
        return await _run_primary(script, timeout, _primary_kwargs(toolchains))
    except LocalTargetRefused:
        raise
    except (SandboxUnavailable, TimeoutError, OSError, asyncssh.Error) as e:
        primary_error = e

    if not _fallback_configured():
        raise primary_error
    logger.warning(
        f"Primary sandbox failed ({primary_error.__class__.__name__}: {primary_error}); "
        "using fallback host."
    )
    return await _run_fallback(script, timeout if timeout > 0 else 120)


async def run_command(command: str, timeout: int = 120) -> SandboxResult:
    """Run a single shell command on the sandbox."""
    return await run_script(command, timeout)


async def close() -> None:
    """Close the fallback shell, if one is open."""
    await _close_shell()


__all__ = [
    "LocalTargetRefused",
    "SandboxResult",
    "SandboxUnavailable",
    "VmBusy",
    "assert_remote_host",
    "close",
    "idle_minutes",
    "reset_idle_minutes",
    "run_command",
    "run_script",
    "set_idle_minutes",
    "status",
]
