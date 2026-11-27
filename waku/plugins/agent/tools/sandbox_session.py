"""One-shot SSH execution on a disposable hypervm.sh VM.

``ssh new@hypervm.sh`` boots a fresh Firecracker microVM per connection. The VM
dies when the connection closes, so there is nothing to keep alive between tool
calls: every call gets its own machine. That shapes the whole module.

Constraints that come from hypervm.sh itself, not from us:

- A VM lives 10 minutes at most, one core, 512 MB RAM, 8 GB disk.
- One VM per network at a time. Calls must be serialised or the second one is
  refused while the first is still running.
- Nothing carries over between two connections, so multi-step work has to be
  sent as one script.

The guard that commands never run on the bot's own machine lives here: the
target is resolved and refused when it points back at this host.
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
_VM_MAX_SECONDS = 600
_RUNNING_MARKER = "__WAKU_VM_RUNNING__"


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
        if app_config.agent_sandbox_password:
            kwargs["password"] = app_config.agent_sandbox_password
    elif app_config.agent_sandbox_password:
        kwargs["password"] = app_config.agent_sandbox_password
    # Otherwise fall back to the SSH agent and ~/.ssh defaults, which is what
    # hypervm.sh expects: it accepts any key and only needs one to identify you.
    return kwargs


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


async def run_script(
    script: str,
    timeout: int = 120,
    *,
    toolchains: str = "",
) -> SandboxResult:
    """Run a shell script on a fresh VM and return its exit status and output.

    ``script`` is piped to the VM's shell on stdin, so multi-line work keeps its
    state inside the single connection. ``toolchains`` selects the hypervm.sh
    profile (``py``, ``js``, ``rs``, ``alpine``, or a ``+``-joined combination).
    """
    if not script.strip():
        raise SandboxUnavailable("script không được để trống.")
    effective = _vm_timeout(timeout)
    username = app_config.agent_sandbox_user or "new"
    if toolchains:
        username = f"{username}+{toolchains}"

    kwargs = _connect_kwargs()
    kwargs["username"] = username
    started = time.monotonic()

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
            conn = await asyncssh.connect(**kwargs)
        except asyncssh.PermissionDenied as e:
            raise VmBusy(
                "hypervm.sh từ chối mở VM: có thể đang build toolchain hoặc network "
                f"đã có VM khác. Thử lại sau ít giây.\n{e}"
            ) from e
        finally:
            _slot.busy_since = None
        try:
            process = await conn.create_process(
                "sh -s", encoding="utf-8", term_type=None
            )
            process.stdin.write(script)
            await process.stdin.drain()
            process.stdin.write_eof()
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=effective
                )
            except TimeoutError:
                raise TimeoutError(
                    f"VM vượt quá {effective}s (giới hạn cứng của hypervm.sh là "
                    f"{_VM_MAX_SECONDS}s) nên đã bị đóng."
                ) from None
        finally:
            conn.close()
            await conn.wait_closed()

    output = (stdout or "") + (stderr or "")
    exit_status = process.exit_status if process.exit_status is not None else -1
    if exit_status != 0:
        refusal = _explain_refusal(stderr or "")
        if refusal:
            output = f"{output}\n[hypervm.sh] {refusal}"
    logger.info(
        f"VM run finished in {time.monotonic() - started:.1f}s "
        f"(exit {exit_status}, {len(output)} chars)"
    )
    return SandboxResult(exit_status=exit_status, output=output, elapsed=time.monotonic() - started)


async def run_command(command: str, timeout: int = 120) -> SandboxResult:
    """Run a single shell command on a fresh VM."""
    return await run_script(command, timeout)


__all__ = [
    "LocalTargetRefused",
    "SandboxResult",
    "SandboxUnavailable",
    "VmBusy",
    "assert_remote_host",
    "run_command",
    "run_script",
]
