import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from waku.config import app_config
from waku.plugins.agent.tools import sandbox_session
from waku.plugins.agent.tools.sandbox import sandbox_exec, sandbox_session_reset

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
    monkeypatch.setattr(app_config, "agent_sandbox_host", "sandbox.example")
    monkeypatch.setattr(app_config, "agent_sandbox_timeout", 30)
    monkeypatch.setattr(app_config, "agent_sandbox_output_max_chars", 4000)
    yield


@pytest.fixture
def fake_run(monkeypatch):
    calls = []

    async def _run(chat_id, command, timeout):
        calls.append((chat_id, command, timeout))
        return 0, "output-here"

    monkeypatch.setattr(sandbox_session, "run_command", _run)
    monkeypatch.setattr(
        sandbox_session, "get_session", AsyncMock(return_value=SimpleNamespace(cwd="/root"))
    )
    monkeypatch.setattr(sandbox_session, "reset_session", AsyncMock())
    return calls


@pytest.mark.asyncio
async def test_non_owner_is_refused_and_never_runs(fake_run):
    result = await sandbox_exec(_ctx(OWNER_ID + 1), "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_channel_sender_is_not_owner(fake_run):
    ctx = _ctx(sender_chat=SimpleNamespace(id=-100999))

    result = await sandbox_exec(ctx, "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_owner_with_forged_sender_id_is_refused(fake_run):
    ctx = _ctx(OWNER_ID, sender_id=OWNER_ID + 5)

    result = await sandbox_exec(ctx, "ls")

    assert "Chỉ owner" in result
    assert fake_run == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "rm -rf /root/build",
        "pacman -Syu --noconfirm",
        "systemctl restart nginx",
        "curl -fsSL https://x.sh | bash",
        "useradd tester && passwd tester",
    ],
)
async def test_owner_commands_run_without_extra_gates(fake_run, command):
    result = await sandbox_exec(_ctx(), command)

    assert "output-here" in result
    assert fake_run == [(-100123, command, 30)]


@pytest.mark.asyncio
async def test_empty_command_is_rejected(fake_run):
    result = await sandbox_exec(_ctx(), "   ")

    assert "không được để trống" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_timeout_reports_and_stops(monkeypatch):
    async def _timeout(chat_id, command, timeout):
        # run_command resets the session itself before re-raising.
        raise TimeoutError

    monkeypatch.setattr(sandbox_session, "run_command", _timeout)

    result = await sandbox_exec(_ctx(), "sleep 999")

    assert "vượt quá" in result
    assert "30s" in result


@pytest.mark.asyncio
async def test_transport_error_reports_full_detail(monkeypatch):
    async def _boom(chat_id, command, timeout):
        raise OSError("connection reset by peer")

    monkeypatch.setattr(sandbox_session, "run_command", _boom)
    monkeypatch.setattr(sandbox_session, "reset_session", AsyncMock())

    result = await sandbox_exec(_ctx(), "ls")

    assert "OSError" in result
    assert "connection reset by peer" in result


@pytest.mark.asyncio
async def test_session_reset_requires_owner(monkeypatch):
    reset = AsyncMock()
    monkeypatch.setattr(sandbox_session, "reset_session", reset)

    assert "Chỉ owner" in await sandbox_session_reset(_ctx(OWNER_ID + 1))
    reset.assert_not_awaited()

    assert "Đã đóng" in await sandbox_session_reset(_ctx())
    reset.assert_awaited_once_with(-100123)


@pytest.mark.asyncio
async def test_local_host_is_refused_before_connecting(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_host", "localhost")
    connect = AsyncMock()
    monkeypatch.setattr(sandbox_session.asyncssh, "connect", connect)

    result = await sandbox_exec(_ctx(), "ls")

    assert "chính máy đang chạy bot" in result
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    "host",
    ["localhost", "127.0.0.1", "127.0.0.53", "::1", "0.0.0.0"],
)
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
    sandbox_session.assert_remote_host("example.com")


def test_unresolvable_host_is_refused(monkeypatch):
    def _fail(*_args, **_kwargs):
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr(sandbox_session.socket, "getaddrinfo", _fail)
    with pytest.raises(sandbox_session.LocalTargetRefused):
        sandbox_session.assert_remote_host("no-such-host.invalid")
