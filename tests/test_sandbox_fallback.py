"""Tests for the fallback sandbox: persistent shell, idle expiry, keepalive setting."""

import asyncio
import os
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncssh
import pytest

from waku.config import app_config
from waku.plugins.agent.tools import sandbox, sandbox_session

OWNER_ID = 5523842976
SH = shutil.which("sh") or "/bin/sh"


# --- A tiny real SSH server whose shell is a local `sh` process --------------


class _FakeSSHServer(asyncssh.SSHServer):
    def connection_made(self, conn):
        self._conn = conn

    def begin_auth(self, username):
        return False  # accept any key

    def session_requested(self):
        return _FakeSession()

class _FakeSession(asyncssh.SSHServerSession):
    """Runs a local sh, so shell state behaves exactly like a real persistent shell."""

    def __init__(self):
        self._chan = None
        self._proc = None
        self._buf = bytearray()

    def connection_made(self, chan):
        self._chan = chan

    def shell_requested(self):
        return True

    def exec_requested(self, command):
        # asyncssh's create_process("sh") arrives as an exec request. Run that
        # command as a local process so the test exercises the real path.
        asyncio.ensure_future(self._run(command))
        return True

    async def _run(self, command):
        proc = await asyncio.create_subprocess_exec(
            SH,
            "-c",
            command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PS1": ""},
        )
        self._proc = proc
        if self._buf:
            proc.stdin.write(bytes(self._buf))
            self._buf.clear()
            await proc.stdin.drain()
        while True:
            chunk = await proc.stdout.read(4096)
            if not chunk:
                break
            self._chan.write(chunk.decode("utf-8", "replace"))
        self._chan.write_eof()

    def data_received(self, data, datatype):
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if self._proc is None:
            self._buf.extend(raw)
            return
        self._proc.stdin.write(raw)
        asyncio.ensure_future(self._proc.stdin.drain())

    def eof_received(self):
        return True

    def connection_lost(self, exc):
        if self._proc is not None:
            self._proc.kill()


@pytest.fixture
async def fake_fallback_server(monkeypatch):
    key_path = tempfile.mktemp(suffix="_hostkey")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key.write_private_key(key_path)

    server = await asyncssh.create_server(
        _FakeSSHServer,
        "127.0.0.1",
        0,
        server_host_keys=[key_path],
        process_factory=None,
    )
    port = server.sockets[0].getsockname()[1]

    # The transport resolves the host and refuses local targets. This server IS
    # local by construction, so bypass only that guard, not the code under test.
    monkeypatch.setattr(sandbox_session, "assert_remote_host", lambda host: None)
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_host", "127.0.0.1")
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_port", port)
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_user", "tester")
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_password", "")
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_key_path", "")

    yield server

    await sandbox_session.close()
    server.close()
    await server.wait_closed()
    if os.path.exists(key_path):
        os.unlink(key_path)


def _ctx(user_id=OWNER_ID):
    client = MagicMock()
    client.send_message = AsyncMock()
    return SimpleNamespace(
        deps=SimpleNamespace(
            user_id=user_id,
            message=SimpleNamespace(
                id=1, from_user=SimpleNamespace(id=user_id, is_bot=False), sender_chat=None
            ),
            chat_id=-100123,
            client=client,
            is_guest_mode=False,
            callback_user=None,
        )
    )


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(app_config, "owners", [OWNER_ID])
    monkeypatch.setattr(app_config, "agent_sandbox_host", "hypervm.sh")
    monkeypatch.setattr(app_config, "agent_sandbox_timeout", 30)
    monkeypatch.setattr(app_config, "agent_sandbox_output_max_chars", 4000)
    monkeypatch.setattr(app_config, "agent_sandbox_idle_minutes", 60)
    sandbox_session.reset_idle_minutes()
    yield
    sandbox_session.reset_idle_minutes()


@pytest.fixture
def primary_down(monkeypatch):
    """Make hypervm.sh unavailable so the fallback path is exercised."""

    async def _down(script, timeout, toolchains):
        raise sandbox_session.VmBusy("hypervm.sh đang bận")

    monkeypatch.setattr(sandbox_session, "_run_primary", _down)


@pytest.mark.asyncio
async def test_fallback_state_survives_between_calls(fake_fallback_server, primary_down):
    first = await sandbox_session.run_command("cd /tmp && echo kept > waku_state.txt")
    assert first.backend == "fallback"
    assert first.exit_status == 0

    second = await sandbox_session.run_command("cat /tmp/waku_state.txt")
    assert second.output.strip() == "kept", "shell state must survive between calls"


@pytest.mark.asyncio
async def test_fallback_reports_real_exit_status(fake_fallback_server, primary_down):
    # A subshell returns a non-zero status without killing the persistent shell.
    result = await sandbox_session.run_command("(exit 7)")
    assert result.exit_status == 7


@pytest.mark.asyncio
async def test_exiting_the_shell_is_reported_and_recovers(
    fake_fallback_server, primary_down
):
    with pytest.raises(sandbox_session.SandboxUnavailable):
        await sandbox_session.run_command("exit 3")

    # The next call must transparently open a fresh shell.
    result = await sandbox_session.run_command("echo back")
    assert result.output.strip() == "back"


@pytest.mark.asyncio
async def test_fallback_captures_stderr(fake_fallback_server, primary_down):
    result = await sandbox_session.run_command("echo oops >&2")
    assert "oops" in result.output


@pytest.mark.asyncio
async def test_fallback_handles_output_without_trailing_newline(
    fake_fallback_server, primary_down
):
    result = await sandbox_session.run_command("printf 'no-newline'")
    assert result.output == "no-newline"


@pytest.mark.asyncio
async def test_shell_is_reused_not_reopened(fake_fallback_server, primary_down):
    await sandbox_session.run_command("true")
    first = sandbox_session._shell
    assert first is not None
    await sandbox_session.run_command("true")
    assert sandbox_session._shell is first, "the same shell should be reused"


@pytest.mark.asyncio
async def test_idle_shell_is_closed_and_reopened(fake_fallback_server, primary_down, monkeypatch):
    await sandbox_session.run_command("true")
    first = sandbox_session._shell
    assert first is not None

    # Pretend the shell has been idle past the window.
    monkeypatch.setattr(sandbox_session, "_idle_seconds", lambda: 0)
    first.last_used -= 120

    await sandbox_session.run_command("true")
    assert sandbox_session._shell is not first, "an idle shell must be replaced"


@pytest.mark.asyncio
async def test_primary_is_used_when_it_works(fake_fallback_server, monkeypatch):
    async def _ok(script, timeout, toolchains):
        return sandbox_session.SandboxResult(0, "from-primary", 0.1, "hypervm")

    monkeypatch.setattr(sandbox_session, "_run_primary", _ok)

    result = await sandbox_session.run_command("ls")

    assert result.backend == "hypervm"
    assert sandbox_session._shell is None, "fallback must not be touched when primary works"


@pytest.mark.asyncio
async def test_no_fallback_configured_reraises_primary_error(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_host", "")

    async def _down(script, timeout, toolchains):
        raise sandbox_session.VmBusy("hypervm.sh đang bận")

    monkeypatch.setattr(sandbox_session, "_run_primary", _down)

    with pytest.raises(sandbox_session.VmBusy):
        await sandbox_session.run_command("ls")


@pytest.mark.asyncio
async def test_local_target_refusal_is_never_failed_over(monkeypatch):
    async def _refused(script, timeout, toolchains):
        raise sandbox_session.LocalTargetRefused("trỏ về máy này")

    monkeypatch.setattr(sandbox_session, "_run_primary", _refused)
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_host", "127.0.0.1")

    with pytest.raises(sandbox_session.LocalTargetRefused):
        await sandbox_session.run_command("ls")


# --- keepalive setting -------------------------------------------------------


def test_idle_minutes_comes_from_config():
    assert sandbox_session.idle_minutes() == 60


def test_idle_minutes_can_be_overridden_and_reset():
    assert sandbox_session.set_idle_minutes(15) == 15
    assert sandbox_session.idle_minutes() == 15
    assert sandbox_session.reset_idle_minutes() == 60


def test_idle_minutes_rejects_zero():
    with pytest.raises(ValueError):
        sandbox_session.set_idle_minutes(0)


@pytest.mark.asyncio
async def test_keepalive_tool_shows_current_setting():
    text = await sandbox.sandbox_keepalive(_ctx(), 0)
    assert "60 phút" in text


@pytest.mark.asyncio
async def test_keepalive_tool_sets_and_resets():
    assert "20 phút" in await sandbox.sandbox_keepalive(_ctx(), 20)
    assert sandbox_session.idle_minutes() == 20
    assert "mặc định" in await sandbox.sandbox_keepalive(_ctx(), -1)
    assert sandbox_session.idle_minutes() == 60


@pytest.mark.asyncio
async def test_keepalive_tool_is_owner_only():
    text = await sandbox.sandbox_keepalive(_ctx(OWNER_ID + 1), 5)
    assert "Chỉ owner" in text
    assert sandbox_session.idle_minutes() == 60


@pytest.mark.asyncio
async def test_exec_reply_names_the_fallback_backend(fake_fallback_server, primary_down):
    text = await sandbox.sandbox_exec(_ctx(), "echo hi")
    assert "dự phòng" in text
    assert "hi" in text
