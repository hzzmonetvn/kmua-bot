from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from waku.config import app_config
from waku.plugins.agent.tools import sandbox, sandbox_session
from waku.plugins.agent.tools.sandbox import (
    classify,
    pop_cancel,
    run_confirmed,
    sandbox_exec,
    sandbox_session_reset,
)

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
    sandbox._pending.clear()
    yield
    sandbox._pending.clear()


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
async def test_blocked_command_never_reaches_transport(fake_run):
    result = await sandbox_exec(_ctx(), "rm -rf /")

    assert "Từ chối" in result
    assert fake_run == []


@pytest.mark.asyncio
async def test_risky_command_waits_for_confirmation(fake_run):
    ctx = _ctx()

    result = await sandbox_exec(ctx, "rm -rf /root/build")

    assert "cần xác nhận" in result
    assert fake_run == []
    ctx.deps.client.send_message.assert_awaited_once()
    # The prompt goes to the owner's DM, never to the chat the request came from.
    assert ctx.deps.client.send_message.await_args.args[0] == OWNER_ID
    assert len(sandbox._pending) == 1


@pytest.mark.asyncio
async def test_confirmed_command_runs_once(fake_run):
    await sandbox_exec(_ctx(), "rm -rf /root/build")
    token = next(iter(sandbox._pending))

    ran, text = await run_confirmed(MagicMock(), token, OWNER_ID)

    assert ran is True
    assert "output-here" in text
    assert len(fake_run) == 1
    assert sandbox._pending == {}

    ran_again, _ = await run_confirmed(MagicMock(), token, OWNER_ID)
    assert ran_again is False
    assert len(fake_run) == 1


@pytest.mark.asyncio
async def test_other_user_cannot_confirm(fake_run):
    await sandbox_exec(_ctx(), "rm -rf /root/build")
    token = next(iter(sandbox._pending))

    ran, text = await run_confirmed(MagicMock(), token, OWNER_ID + 1)

    assert ran is False
    assert "Chỉ owner" in text
    assert fake_run == []


@pytest.mark.asyncio
async def test_cancel_removes_pending_without_running(fake_run):
    await sandbox_exec(_ctx(), "rm -rf /root/build")
    token = next(iter(sandbox._pending))

    assert pop_cancel(token, OWNER_ID + 1) is False
    assert pop_cancel(token, OWNER_ID) is True
    assert sandbox._pending == {}
    assert fake_run == []


@pytest.mark.asyncio
async def test_allowlisted_command_runs_directly(fake_run):
    result = await sandbox_exec(_ctx(), "ls -la")

    assert "output-here" in result
    assert fake_run == [(-100123, "ls -la", 30)]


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


def test_configured_block_pattern_is_honoured(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_blocked_patterns", ["forbidden-tool"])

    verdict, reason = classify("forbidden-tool --now")

    assert verdict == "block"
    assert "forbidden-tool" in reason


def test_configured_confirm_pattern_is_honoured(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_confirm_patterns", ["deploy.sh"])

    assert classify("./deploy.sh prod")[0] == "confirm"


def test_classify_returns_reason_for_confirm():
    verdict, reason = classify("systemctl restart nginx")

    assert verdict == "confirm"
    assert reason == "điều khiển service"
