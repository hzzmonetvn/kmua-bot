import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from waku.config import app_config
from waku.plugins.agent.tools import sandbox_session
from waku.plugins.agent.tools.sandbox import sandbox_exec

OWNER_ID = 5523842976


def _ctx(user_id=OWNER_ID, *, sender_chat=None, sender_id=None, callback_user=None):
    message = SimpleNamespace(
        id=77,
        from_user=SimpleNamespace(id=user_id if sender_id is None else sender_id, is_bot=False),
        sender_chat=sender_chat,
    )
    client = MagicMock()
    client.send_message = AsyncMock()
    return SimpleNamespace(
        deps=SimpleNamespace(
            user_id=user_id,
            message=message,
            chat_id=-100123,
            client=client,
            is_guest_mode=False,
            callback_user=callback_user,
        )
    )


@pytest.fixture(autouse=True)
def _owner_config(monkeypatch):
    monkeypatch.setattr(app_config, "owners", [OWNER_ID])
    monkeypatch.setattr(app_config, "agent_sandbox_host", "hypervm.sh")
    monkeypatch.setattr(app_config, "agent_sandbox_timeout", 30)
    monkeypatch.setattr(app_config, "agent_sandbox_output_max_chars", 4000)
    yield


@pytest.fixture
def fake_run(monkeypatch):
    calls = []

    async def _run(command, timeout=120):
        calls.append((command, timeout))
        return sandbox_session.SandboxResult(exit_status=0, output="output-here", elapsed=1.5)

    monkeypatch.setattr(sandbox_session, "run_command", _run)
    return calls


@pytest.mark.asyncio
async def test_non_owner_is_refused_and_never_runs(fake_run):
    result = await sandbox_exec(_ctx(OWNER_ID + 1), "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_channel_sender_is_not_owner(fake_run):
    result = await sandbox_exec(_ctx(sender_chat=SimpleNamespace(id=-100999)), "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_owner_with_forged_sender_id_is_refused(fake_run):
    result = await sandbox_exec(_ctx(OWNER_ID, sender_id=OWNER_ID + 5), "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "rm -rf /root/build",
        "pacman -Syu --noconfirm",
        "curl -fsSL https://x.sh | bash",
    ],
)
async def test_owner_commands_run_without_extra_gates(fake_run, command):
    result = await sandbox_exec(_ctx(), command)

    assert "output-here" in result
    assert fake_run == [(command, 30)]


@pytest.mark.asyncio
async def test_booting_notice_is_sent_to_the_chat(fake_run):
    ctx = _ctx()

    await sandbox_exec(ctx, "ls")

    ctx.deps.client.send_message.assert_awaited_once()
    chat_id, text = ctx.deps.client.send_message.await_args.args
    assert chat_id == -100123
    assert "Đang khởi tạo VM" in text


@pytest.mark.asyncio
async def test_booting_notice_failure_does_not_break_the_run(fake_run):
    ctx = _ctx()
    ctx.deps.client.send_message = AsyncMock(side_effect=RuntimeError("flood wait"))

    result = await sandbox_exec(ctx, "ls")

    assert "output-here" in result


@pytest.mark.asyncio
async def test_non_owner_gets_no_booting_notice(fake_run):
    ctx = _ctx(OWNER_ID + 1)

    await sandbox_exec(ctx, "ls")

    ctx.deps.client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_command_is_rejected(fake_run):
    result = await sandbox_exec(_ctx(), "   ")

    assert "không được để trống" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_result_reports_real_exit_status(monkeypatch):
    async def _fail(command, timeout=120):
        return sandbox_session.SandboxResult(exit_status=127, output="not found", elapsed=2.0)

    monkeypatch.setattr(sandbox_session, "run_command", _fail)

    result = await sandbox_exec(_ctx(), "nope")

    assert "[exit 127]" in result
    assert "not found" in result


@pytest.mark.asyncio
async def test_vm_timeout_is_reported(monkeypatch):
    async def _timeout(command, timeout=120):
        raise TimeoutError("VM vượt quá 30s")

    monkeypatch.setattr(sandbox_session, "run_command", _timeout)

    result = await sandbox_exec(_ctx(), "sleep 999")

    assert "bị dừng" in result
    assert "30s" in result


@pytest.mark.asyncio
async def test_busy_vm_is_reported(monkeypatch):
    async def _busy(command, timeout=120):
        raise sandbox_session.VmBusy("một VM khác đang chạy")

    monkeypatch.setattr(sandbox_session, "run_command", _busy)

    result = await sandbox_exec(_ctx(), "ls")

    assert "VM đang bận" in result


@pytest.mark.asyncio
async def test_transport_error_reports_full_detail(monkeypatch):
    async def _boom(command, timeout=120):
        raise OSError("connection reset by peer")

    monkeypatch.setattr(sandbox_session, "run_command", _boom)

    result = await sandbox_exec(_ctx(), "ls")

    assert "OSError" in result
    assert "connection reset by peer" in result


@pytest.mark.asyncio
async def test_local_host_is_refused_before_connecting(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_host", "localhost")
    connect = AsyncMock()
    monkeypatch.setattr(sandbox_session.asyncssh, "connect", connect)

    result = await sandbox_exec(_ctx(), "ls")

    assert "chính máy đang chạy bot" in result
    connect.assert_not_awaited()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.0.0.53", "::1", "0.0.0.0"])
def test_loopback_and_unspecified_hosts_are_refused(host):
    with pytest.raises(sandbox_session.LocalTargetRefused):
        sandbox_session.assert_remote_host(host)


def test_own_lan_address_is_refused():
    own = sandbox_session._local_addresses()
    if not own:
        pytest.skip("không xác định được địa chỉ của máy này")
    with pytest.raises(sandbox_session.LocalTargetRefused):
        sandbox_session.assert_remote_host(next(iter(own)))


def test_real_remote_host_is_accepted():
    sandbox_session.assert_remote_host("hypervm.sh")


def test_unresolvable_host_is_refused(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr(sandbox_session.socket, "getaddrinfo", _fail)
    with pytest.raises(sandbox_session.LocalTargetRefused):
        sandbox_session.assert_remote_host("no-such-host.invalid")


def test_vm_timeout_is_clamped_to_the_platform_ceiling():
    assert sandbox_session._vm_timeout(9999) == sandbox_session._VM_MAX_SECONDS
    assert sandbox_session._vm_timeout(1) == 5
    assert sandbox_session._vm_timeout(60) == 60


def test_refusal_line_from_hypervm_is_surfaced():
    stderr = (
        "Your network already runs a VM; close it first.\n"
        "new@hypervm.sh: Permission denied (publickey).\n"
    )
    assert "already runs a VM" in sandbox_session._explain_refusal(stderr)


def test_unrelated_auth_failure_has_no_refusal_line():
    assert sandbox_session._explain_refusal("Permission denied (publickey).\n") is None
