import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncssh
import pytest

from waku.config import app_config
from waku.plugins.agent.tools import sandbox_session as sandbox


class _TokenServer(asyncssh.SSHServer):
    def begin_auth(self, username):
        assert username == "ibssh_test_token"
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("matching_key", [True, False])
async def test_instabox_checks_host_key_before_running(monkeypatch, matching_key):
    key = asyncssh.generate_private_key("ssh-ed25519")
    ran = []

    async def fake_shell(process):
        assert process.command == "sh -s"
        ran.append(await process.stdin.read())
        process.stdout.write("from remote shell\n")
        process.exit(0)

    async with asyncssh.listen(
        "127.0.0.1", 0, server_factory=_TokenServer,
        server_host_keys=[key], process_factory=fake_shell,
    ) as server:
        pin = key if matching_key else asyncssh.generate_private_key("ssh-ed25519")
        monkeypatch.setattr(app_config, "agent_sandbox_host", "ssh.instabox.sh")
        monkeypatch.setattr(app_config, "agent_sandbox_port", server.get_port())
        monkeypatch.setattr(app_config, "agent_sandbox_instabox_token", "ibssh_test_token")
        monkeypatch.setattr(app_config, "agent_sandbox_host_key_fingerprint", pin.get_fingerprint())
        monkeypatch.setattr(app_config, "agent_sandbox_fallback_host", "unused.example")
        kwargs_for = sandbox._kwargs_for
        monkeypatch.setattr(sandbox, "_kwargs_for", lambda _, *args: kwargs_for("127.0.0.1", *args))
        monkeypatch.setattr(sandbox, "assert_remote_host", lambda _: None)

        async def no_fallback(*args):
            pytest.fail("Instabox must never retry a command on another host")

        monkeypatch.setattr(sandbox, "_run_fallback", no_fallback)
        if matching_key:
            result = await sandbox.run_script("printf 'probe\\n'", 5)
            assert result.backend == "instabox"
            assert result.exit_status == 0
            assert result.output == "from remote shell\n"
            assert ran == ["printf 'probe\\n'"]
        else:
            with pytest.raises(sandbox.SandboxUnavailable, match="fingerprint"):
                await sandbox.run_script("printf 'probe\\n'", 5)
            assert not ran


@pytest.mark.asyncio
async def test_instabox_no_deadline_sends_ssh_terminate_on_cancel(monkeypatch):
    started = asyncio.Event()

    async def communicate():
        started.set()
        await asyncio.Future()

    process = SimpleNamespace(
        stdin=SimpleNamespace(write=MagicMock(), drain=AsyncMock(), write_eof=MagicMock()),
        communicate=communicate, terminate=MagicMock(), kill=MagicMock(), wait_closed=AsyncMock(),
    )
    conn = SimpleNamespace(create_process=AsyncMock(return_value=process), close=MagicMock(), wait_closed=AsyncMock())
    monkeypatch.setattr(sandbox.asyncssh, "connect", AsyncMock(return_value=conn))
    task = asyncio.create_task(sandbox._run_one_shot("sleep 1", 0, {}, "instabox"))
    async with asyncio.timeout(2):
        await started.wait()
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    process.terminate.assert_called_once_with()
    process.kill.assert_not_called()
    conn.close.assert_called_once_with()
