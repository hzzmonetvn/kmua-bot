import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kmua.plugins import reload, version


OWNER_ID = 5523842976


def _user(user_id=OWNER_ID, *, is_bot=False):
    return SimpleNamespace(id=user_id, is_bot=is_bot)


def _message(chat_id=OWNER_ID, message_id=41, *, sender_chat=None):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        id=message_id,
        from_user=_user(is_bot=True),
        sender_chat=sender_chat,
        reply_text=AsyncMock(),
        edit_text=AsyncMock(),
    )


def _query(message, data, user=None):
    return SimpleNamespace(
        message=message,
        data=data,
        from_user=_user() if user is None else user,
        answer=AsyncMock(),
    )


@pytest.fixture(autouse=True)
def _clear_confirmations():
    reload._PENDING_CONFIRMATIONS.clear()
    version._CONFIG_CONFIRMATIONS.clear()
    version._PENDING_PROVIDER_DELETES.clear()
    version._SESSIONS.clear()
    yield
    reload._PENDING_CONFIRMATIONS.clear()
    version._CONFIG_CONFIRMATIONS.clear()
    version._PENDING_PROVIDER_DELETES.clear()
    version._SESSIONS.clear()


@pytest.mark.asyncio
async def test_owner_restart_request_rejects_non_owner_without_sending():
    client = SimpleNamespace(send_message=AsyncMock())
    with pytest.raises(PermissionError):
        await reload.request_owner_restart(client, OWNER_ID + 1)
    client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_restart_requires_exact_confirmation_and_never_reloads(monkeypatch):
    monkeypatch.setenv("WAKU_SUPERVISED_RESTART", "1")
    message = _message()
    client = SimpleNamespace(send_message=AsyncMock(return_value=message))
    create_task = AsyncMock()

    def avoid_process_exit(coroutine):
        coroutine.close()

    monkeypatch.setattr(reload.asyncio, "create_task", avoid_process_exit)
    monkeypatch.setattr(reload, "reload_config", lambda: pytest.fail("restart reloaded config"))
    monkeypatch.setattr(reload, "_save_pending_reload_status", create_task)

    assert await reload.request_owner_restart(client, OWNER_ID) is message
    client.send_message.assert_awaited_once()
    assert client.send_message.await_args.args[0] == OWNER_ID

    wrong_chat = _query(_message(chat_id=OWNER_ID + 1), "restart_owner confirm")
    await reload.restart_owner_callback(client, wrong_chat)
    wrong_chat.answer.assert_awaited_once()
    create_task.assert_not_awaited()

    wrong_user = _query(message, "restart_owner confirm", _user(OWNER_ID + 1))
    await reload.restart_owner_callback(client, wrong_user)
    wrong_user.answer.assert_awaited_once()
    create_task.assert_not_awaited()

    confirmed = _query(message, "restart_owner confirm")
    await reload.restart_owner_callback(client, confirmed)
    create_task.assert_awaited_once_with(message, OWNER_ID, [])
    message.edit_text.assert_awaited_once()
    await reload.restart_owner_callback(client, confirmed)
    assert create_task.await_count == 1


@pytest.mark.asyncio
async def test_restart_confirmation_expires_and_cancel_consumes(monkeypatch):
    monkeypatch.setenv("WAKU_SUPERVISED_RESTART", "1")
    message = _message()
    client = SimpleNamespace(send_message=AsyncMock(return_value=message))
    await reload.request_owner_restart(client, OWNER_ID)
    key = (OWNER_ID, message.id)
    user_id, action, _ = reload._PENDING_CONFIRMATIONS[key]
    reload._PENDING_CONFIRMATIONS[key] = (user_id, action, time.monotonic() - 301)
    query = _query(message, "restart_owner confirm")
    await reload.restart_owner_callback(client, query)
    message.edit_text.assert_not_awaited()

    await reload.request_owner_restart(client, OWNER_ID)
    query.data = "restart_owner cancel"
    await reload.restart_owner_callback(client, query)
    message.edit_text.assert_awaited_once()
    query.data = "restart_owner confirm"
    await reload.restart_owner_callback(client, query)
    assert message.edit_text.await_count == 1


@pytest.mark.asyncio
async def test_reload_command_and_callback_recheck_real_admin(monkeypatch):
    db_user = SimpleNamespace(is_bot_global_admin=True)
    get_user = AsyncMock(return_value=db_user)
    monkeypatch.setattr(reload.database, "get_user_by_id", get_user)
    monkeypatch.setattr(reload.app_config, "owners", [])
    client = SimpleNamespace()
    message = _message()
    message.from_user = _user()
    reply = _message(message_id=42)
    message.reply_text.return_value = reply
    await reload.reload_command(client, message)
    assert (OWNER_ID, 42) in reload._PENDING_CONFIRMATIONS

    get_user.return_value = SimpleNamespace(is_bot_global_admin=False)
    callback = _query(reply, f"reload_cfg confirm {OWNER_ID}")
    await reload.reload_callback(client, callback)
    callback.answer.assert_awaited_once()
    assert (OWNER_ID, 42) in reload._PENDING_CONFIRMATIONS
    reply.edit_text.assert_not_awaited()

    anonymous = _message(sender_chat=SimpleNamespace(id=-1000))
    await reload.reload_command(client, anonymous)
    anonymous.reply_text.assert_awaited_once()
    assert not await reload._is_reload_admin(_user(1087968824))


@pytest.mark.asyncio
async def test_config_reload_confirmation_rechecks_admin_and_is_single_use(monkeypatch):
    db_user = SimpleNamespace(is_bot_global_admin=True)
    get_user = AsyncMock(return_value=db_user)
    monkeypatch.setattr(version.database, "get_user_by_id", get_user)
    monkeypatch.setattr(version.app_config, "owners", [])
    run_reload = AsyncMock()
    monkeypatch.setattr(version, "_run_reload", run_reload)
    message = _message()
    client = SimpleNamespace()
    request = _query(message, f"runtime_config|reload|{OWNER_ID}")
    version._SESSIONS[OWNER_ID] = version.ConfigSession(message_key=(message.chat.id, message.id))
    await version.config_callback(client, request)
    assert (OWNER_ID, message.id) in version._CONFIG_CONFIRMATIONS

    get_user.return_value = SimpleNamespace(is_bot_global_admin=False)
    confirm = _query(message, f"runtime_config|reload_confirm|{OWNER_ID}")
    await version.config_callback(client, confirm)
    run_reload.assert_not_awaited()

    get_user.return_value = db_user
    await version.config_callback(client, confirm)
    run_reload.assert_awaited_once_with(message, OWNER_ID)
    await version.config_callback(client, confirm)
    assert run_reload.await_count == 1


@pytest.mark.asyncio
async def test_config_rejects_anonymous_and_expired_confirmation(monkeypatch):
    get_user = AsyncMock(return_value=SimpleNamespace(is_bot_global_admin=True))
    monkeypatch.setattr(version.database, "get_user_by_id", get_user)
    monkeypatch.setattr(version.app_config, "owners", [])
    message = _message(sender_chat=SimpleNamespace(id=-100))
    await version.config_command(SimpleNamespace(), message)
    assert message.reply_text.await_count == 1
    get_user.assert_not_awaited()
    assert not await version._is_admin(_user(1087968824))

    message.sender_chat = None
    run_reload = AsyncMock()
    monkeypatch.setattr(version, "_run_reload", run_reload)
    key = (message.chat.id, message.id)
    version._CONFIG_CONFIRMATIONS[key] = (OWNER_ID, time.monotonic() - 301)
    version._SESSIONS[OWNER_ID] = version.ConfigSession(message_key=key)
    await version.config_callback(SimpleNamespace(), _query(message, f"runtime_config|reload_confirm|{OWNER_ID}"))
    run_reload.assert_not_awaited()


@pytest.mark.asyncio
async def test_config_provider_delete_requires_fresh_session_and_one_use(tmp_path, monkeypatch):
    settings = tmp_path / "settings.toml"
    settings.write_text('[agent_providers.docs]\nurl = "https://example.com"\nkey = ""\ntype = "chat_completions"\n')
    monkeypatch.setattr(version, "_SETTINGS_PATH", settings)
    monkeypatch.setattr(version.app_config, "owners", [OWNER_ID])
    message = _message()
    key = (message.chat.id, message.id)
    version._SESSIONS[OWNER_ID] = version.ConfigSession(message_key=key, providers={"p0": "docs"})
    request = _query(message, f"runtime_config|provider_delete|{OWNER_ID}|docs")
    confirm = _query(message, f"runtime_config|provider_delete_confirm|{OWNER_ID}|docs")

    await version.config_callback(SimpleNamespace(), confirm)
    assert "[agent_providers.docs]" in settings.read_text()
    await version.config_callback(SimpleNamespace(), request)
    await version.config_callback(SimpleNamespace(), _query(message, f"runtime_config|root|{OWNER_ID}"))
    await version.config_callback(SimpleNamespace(), confirm)
    assert "[agent_providers.docs]" in settings.read_text()
    await version.config_callback(SimpleNamespace(), request)
    await version.config_callback(SimpleNamespace(), confirm)
    assert "[agent_providers.docs]" not in settings.read_text()
    await version.config_callback(SimpleNamespace(), confirm)
    assert confirm.answer.await_count == 4


@pytest.mark.asyncio
async def test_config_provider_delete_expires_and_rejects_wrong_provider(tmp_path, monkeypatch):
    settings = tmp_path / "settings.toml"
    settings.write_text('[agent_providers.docs]\nurl = "https://example.com"\nkey = ""\ntype = "chat_completions"\n')
    monkeypatch.setattr(version, "_SETTINGS_PATH", settings)
    monkeypatch.setattr(version.app_config, "owners", [OWNER_ID])
    message = _message()
    key = (message.chat.id, message.id)
    version._SESSIONS[OWNER_ID] = version.ConfigSession(message_key=key, providers={"p0": "docs"})
    request = _query(message, f"runtime_config|provider_delete|{OWNER_ID}|docs")
    confirm = _query(message, f"runtime_config|provider_delete_confirm|{OWNER_ID}|docs")
    await version.config_callback(SimpleNamespace(), request)
    await version.config_callback(SimpleNamespace(), _query(message, f"runtime_config|provider_delete_confirm|{OWNER_ID}|other"))
    await version.config_callback(SimpleNamespace(), confirm)
    assert "[agent_providers.docs]" in settings.read_text()

    await version.config_callback(SimpleNamespace(), request)
    pending = version._PENDING_PROVIDER_DELETES[OWNER_ID]
    pending.created_at = time.monotonic() - version._CONFIG_CONFIRM_TTL_SECONDS - 1
    await version.config_callback(SimpleNamespace(), confirm)
    assert "[agent_providers.docs]" in settings.read_text()


@pytest.mark.asyncio
async def test_config_callbacks_reject_stale_message_and_malformed_data(monkeypatch):
    monkeypatch.setattr(version.app_config, "owners", [OWNER_ID])
    message = _message()
    version._SESSIONS[OWNER_ID] = version.ConfigSession(message_key=(OWNER_ID, message.id + 1))
    stale = _query(message, f"runtime_config|reload|{OWNER_ID}")
    await version.config_callback(SimpleNamespace(), stale)
    assert (OWNER_ID, message.id) not in version._CONFIG_CONFIRMATIONS
    for data in ("runtime_config|", "runtime_config|group|invalid", f"runtime_config|group|{OWNER_ID}|g0|invalid", f"runtime_config|view|{OWNER_ID}"):
        query = _query(message, data)
        await version.config_callback(SimpleNamespace(), query)
        query.answer.assert_awaited_once()
    message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsupervised_restart_and_reload_do_not_exit(monkeypatch):
    monkeypatch.delenv("WAKU_SUPERVISED_RESTART", raising=False)
    client = SimpleNamespace(send_message=AsyncMock())
    with pytest.raises(RuntimeError, match="supervised"):
        await reload.request_owner_restart(client, OWNER_ID)
    client.send_message.assert_not_awaited()
    message = _message()
    reload._register_confirmation(message, OWNER_ID, "restart")
    restart = _query(message, "restart_owner confirm")
    await reload.restart_owner_callback(client, restart)
    message.edit_text.assert_not_awaited()

    with patch.object(reload, "reload_config", side_effect=AssertionError("reload must not run")):
        reload._register_confirmation(message, OWNER_ID, "reload")
        await reload.reload_callback(client, _query(message, f"reload_cfg confirm {OWNER_ID}"))
    with patch.object(version, "reload_config", side_effect=AssertionError("reload must not run")):
        await version._run_reload(message, OWNER_ID)
    assert message.edit_text.await_count == 1
