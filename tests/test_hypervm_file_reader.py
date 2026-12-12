from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai import ModelRetry

from kmua.config import app_config
from kmua.plugins.agent.tools import file_reader, prepare, sandbox_exec, sandbox_session


def context(*, sender=10, guest=False, with_document=True, reply=False):
    chat = SimpleNamespace(id=20)
    document = SimpleNamespace(file_size=8, file_name="sample.txt", mime_type="text/plain")
    message = SimpleNamespace(
        chat=chat, sender_chat=None, from_user=SimpleNamespace(id=sender, is_bot=False),
        document=document if with_document and not reply else None,
        reply_to_message=SimpleNamespace(chat=chat, document=document) if reply else None,
    )
    client = SimpleNamespace(download_media=AsyncMock(return_value=b"contents"))
    return SimpleNamespace(deps=SimpleNamespace(
        message=message, user_id=sender, chat_id=chat.id, is_guest_mode=guest,
        callback_user=None, client=client,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [False, True])
async def test_users_read_only_the_attachment_on_hypervm(monkeypatch, reply):
    ctx = context(reply=reply)
    monkeypatch.setattr(app_config, "owners", [11])
    monkeypatch.setattr(app_config, "agent_hypervm_host_key_fingerprint", "SHA256:" + "a" * 43)
    hypervm = AsyncMock(return_value=sandbox_session.SandboxResult(0, "contents", 0.5))
    owner_script = AsyncMock()
    monkeypatch.setattr(sandbox_session, "run_hypervm_file_script", hypervm)
    monkeypatch.setattr(sandbox_session, "run_script", owner_script)
    tool_def = object()
    assert await prepare.prepare_vm_file_reader(ctx, tool_def) is tool_def
    assert await prepare.prepare_sandbox_tools(ctx, tool_def) is None
    assert "contents" in await file_reader.read_file_via_vm(ctx, "summarize")
    source = ctx.deps.message.reply_to_message if reply else ctx.deps.message
    ctx.deps.client.download_media.assert_awaited_once_with(message=source, in_memory=True)
    assert "Y29udGVudHM=" in hypervm.await_args.args[0]
    assert "summarize" not in hypervm.await_args.args[0]
    assert "owner" in await sandbox_exec(ctx, "true")
    owner_script.assert_not_awaited()


@pytest.mark.asyncio
async def test_reader_rejects_unverified_and_missing_inputs_before_download(monkeypatch):
    monkeypatch.setattr(app_config, "owners", [])
    monkeypatch.setattr(app_config, "agent_hypervm_host_key_fingerprint", "SHA256:" + "a" * 43)
    for ctx in (context(guest=True), context(with_document=False), context(reply=True)):
        if ctx.deps.message.reply_to_message:
            ctx.deps.message.reply_to_message.chat = SimpleNamespace(id=21)
        assert await prepare.prepare_vm_file_reader(ctx, object()) is None
        with pytest.raises(ModelRetry):
            await file_reader.read_file_via_vm(ctx)
        ctx.deps.client.download_media.assert_not_awaited()

    ctx = context()
    ctx.deps.message.document.file_size = 17 * 1024 * 1024
    with pytest.raises(ModelRetry, match="16 MB"):
        await file_reader.read_file_via_vm(ctx)
    monkeypatch.setattr(app_config, "agent_hypervm_host_key_fingerprint", "")
    assert await prepare.prepare_vm_file_reader(ctx, object()) is None
    with pytest.raises(ModelRetry, match="chưa được bật"):
        await file_reader.read_file_via_vm(ctx)
    ctx.deps.client.download_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_hypervm_never_inherits_owner_endpoint_credentials_or_fallback(monkeypatch):
    monkeypatch.setattr(app_config, "agent_sandbox_host", "ssh.instabox.sh")
    monkeypatch.setattr(app_config, "agent_sandbox_key_path", "/unused/owner-key")
    monkeypatch.setattr(app_config, "agent_sandbox_fallback_host", "backup.invalid")
    pin = "SHA256:" + "a" * 43
    monkeypatch.setattr(app_config, "agent_hypervm_host_key_fingerprint", pin)
    verified_remote = []
    monkeypatch.setattr(sandbox_session, "assert_remote_host", verified_remote.append)
    runner = AsyncMock(side_effect=OSError("offline"))
    fallback = AsyncMock()
    monkeypatch.setattr(sandbox_session, "_run_one_shot", runner)
    monkeypatch.setattr(sandbox_session, "_run_fallback", fallback)

    with pytest.raises(OSError, match="offline"):
        await sandbox_session.run_hypervm_file_script("true", 0)

    assert verified_remote == ["hypervm.sh"]
    _, timeout, kwargs, backend = runner.await_args.args
    assert (timeout, backend) == (120, "hypervm")
    assert (kwargs["host"], kwargs["port"], kwargs["username"]) == ("hypervm.sh", 22, "new")
    assert kwargs["agent_path"] is None and kwargs["agent_forwarding"] is False and kwargs["config"] is None
    assert kwargs["client_keys"][0].get_algorithm() == "ssh-ed25519"
    validator = kwargs["client_factory"]()
    assert not validator.validate_host_public_key("hypervm.sh", "", 22, SimpleNamespace(get_fingerprint=lambda: "another key"))
    assert validator.validate_host_public_key("hypervm.sh", "", 22, SimpleNamespace(get_fingerprint=lambda: pin))
    fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_verified_owner_keeps_configured_file_reader(monkeypatch):
    monkeypatch.setattr(app_config, "owners", [11])
    monkeypatch.setattr(app_config, "agent_sandbox_host", "ssh.instabox.sh")
    monkeypatch.setattr(app_config, "agent_hypervm_host_key_fingerprint", "")
    ctx = context(sender=11)
    owner_script = AsyncMock(return_value=sandbox_session.SandboxResult(0, "contents", 0.5))
    monkeypatch.setattr(sandbox_session, "run_script", owner_script)
    tool_def = object()
    assert await prepare.prepare_vm_file_reader(ctx, tool_def) is tool_def
    assert await prepare.prepare_sandbox_tools(ctx, tool_def) is tool_def
    assert "contents" in await file_reader.read_file_via_vm(ctx)
    owner_script.assert_awaited_once()
