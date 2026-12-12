import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram import StopPropagation
from pyrogram.enums import ChatType
from pyrogram.types import Chat, Message, User

from kmua.database.models import ChatConfig
from kmua.plugins import chatconfig, version
from kmua.plugins.middlewares import before


def _parse(tmp_path: Path, monkeypatch, content: str):
    settings_path = tmp_path / "settings.toml"
    settings_path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(version, "_SETTINGS_PATH", settings_path)
    return version._parse_settings()


def test_parse_settings_groups_current_unnumbered_format(tmp_path, monkeypatch):
    groups, entries, providers = _parse(
        tmp_path,
        monkeypatch,
        '''
token = "secret"
timezone = "Asia/Ho_Chi_Minh"
webapp = true
webapp_url = "https://example.com"
discord_enabled = false
agent = true
agent_model = "default/model"
manyacg_api_url = "https://api.example.com"
agent_sticker_memory = true
agent_periodic_reaction_interval = 5

[agent_providers.default]
url = "https://llm.example.com/v1"
key = "provider-secret"
type = "chat_completions"
''',
    )

    assert [group.group_id for group in groups] == [
        "general",
        "webapp",
        "discord",
        "agent",
        "manyacg",
        "sticker",
        "business",
        "providers",
    ]
    assert {key for group in groups for key in group.keys} == {
        key for key, entry in entries.items() if entry.table is None
    }
    assert providers == ["default"]


def test_parse_settings_preserves_legacy_numbered_groups(tmp_path, monkeypatch):
    groups, _, _ = _parse(
        tmp_path,
        monkeypatch,
        '''
# 1. General
lang = "vi-VN"
# 2. Agent
agent = true
# 3. Hidden legacy section
token = "secret"
''',
    )

    assert [(group.group_id, group.keys) for group in groups] == [
        ("g1", ["lang"]),
        ("g2", ["agent"]),
        ("business", ["business_chat_enabled"]),
    ]


def test_parse_settings_ignores_assignments_inside_multiline_prompt(tmp_path, monkeypatch):
    groups, entries, _ = _parse(
        tmp_path,
        monkeypatch,
        '''
agent_prompt = """
fake_key = "not a setting"
"""
agent_model = "default/model"
''',
    )

    assert set(entries) == {"agent_prompt", "agent_model", "business_chat_enabled"}
    assert groups[0].group_id == "agent"
    assert groups[0].keys == ["agent_prompt", "agent_model"]
    assert entries["agent_prompt"].value == 'fake_key = "not a setting"\n'
    assert entries["agent_prompt"].line_end_index == 3


def test_write_entry_replaces_full_multiline_block_and_preserves_newlines(
    tmp_path, monkeypatch
):
    _, entries, _ = _parse(
        tmp_path,
        monkeypatch,
        '''
agent_prompt = """
Dòng đầu tiên.
Dòng thứ hai có "dấu ngoặc" và đường dẫn.
"""
agent_model = "default/model"
''',
    )
    new_prompt = "Câu đầu.\nCâu thứ hai có \"trích dẫn\".\nCâu cuối."

    version._write_entry(entries["agent_prompt"], new_prompt)

    text = version._settings_text()
    assert "Dòng đầu tiên" not in text
    assert 'agent_model = "default/model"' in text
    _, updated_entries, _ = version._parse_settings()
    assert updated_entries["agent_prompt"].value == new_prompt


def test_write_entry_repairs_multiline_string_corrupted_by_old_editor(
    tmp_path, monkeypatch
):
    _, entries, _ = _parse(
        tmp_path,
        monkeypatch,
        '''
agent_prompt = "Dòng đầu tiên.
Dòng cũ có \\"trích dẫn\\".
Dòng cuối."
agent_model = "default/model"
''',
    )
    entry = entries["agent_prompt"]
    assert entry.value == 'Dòng đầu tiên.\nDòng cũ có "trích dẫn".\nDòng cuối.'
    assert entry.line_end_index == 3

    version._write_entry(entry, "Prompt mới.\nVẫn đủ hai dòng.")

    parsed = tomllib.loads(version._settings_text())
    assert parsed["agent_prompt"] == "Prompt mới.\nVẫn đủ hai dòng."
    assert parsed["agent_model"] == "default/model"


def test_group_markup_paginates_long_groups(tmp_path, monkeypatch):
    settings = "\n".join(f'agent_option_{index} = "value-{index}"' for index in range(12))
    _parse(tmp_path, monkeypatch, settings)
    version._SESSIONS.clear()

    text, markup = version._group_markup(123, "agent", 0)

    assert "Page: <b>1/2</b>" in text
    assert "agent_option_0" in text
    assert "agent_option_10" not in text
    assert sum(len(row) for row in markup.inline_keyboard) <= version._VAR_PAGE_SIZE + 3


def test_add_and_delete_provider_are_separate_operations(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.toml"
    settings_path.write_text('agent = true\n', encoding="utf-8")
    monkeypatch.setattr(version, "_SETTINGS_PATH", settings_path)

    version._add_provider("new-provider")
    assert "[agent_providers.new-provider]" in settings_path.read_text(encoding="utf-8")

    version._delete_provider("new-provider")
    assert "[agent_providers.new-provider]" not in settings_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_config_private_opens_and_edits_menu_with_real_reply_api(monkeypatch):
    user = User(id=42, is_bot=False)
    chat = Chat(id=42, type=ChatType.PRIVATE)
    client = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
    client.send_message.return_value = Message(client=client, id=2, chat=chat)
    message = Message(client=client, id=1, from_user=user, chat=chat, text="/config")
    monkeypatch.setattr(version.app_config, "owners", [42])
    monkeypatch.setattr(version, "_SESSIONS", {})
    monkeypatch.setattr(version, "runtime_info_telegram_text", lambda: "Settings")

    await version.config_command(client, message)

    options = client.send_message.await_args.kwargs
    assert options["link_preview_options"].is_disabled
    assert options["reply_markup"].inline_keyboard[0][0].callback_data == "runtime_config|groups|42|0"
    await version._edit_menu(client.send_message.return_value, "Next", options["reply_markup"])
    assert client.edit_message_text.await_args.kwargs["link_preview_options"].is_disabled


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", [ChatType.GROUP, ChatType.SUPERGROUP])
async def test_config_group_builds_menu_and_verification_toggle(monkeypatch, chat_type):
    user = User(id=42, is_bot=False)
    chat = Chat(id=-42, type=chat_type, title="Test")
    client = SimpleNamespace(send_message=AsyncMock())
    message = Message(client=client, id=1, from_user=user, chat=chat, text="/config")
    config = ChatConfig(verify_enabled=False)
    monkeypatch.setattr(chatconfig.common, "can_user_manage_bot_in_chat", AsyncMock(return_value=True))
    monkeypatch.setattr(chatconfig.database, "get_chat_config", AsyncMock(return_value=config))
    monkeypatch.setattr(chatconfig.database, "update_chat_config", AsyncMock(return_value=config))
    monkeypatch.setattr(chatconfig, "chat_panel_button", lambda *_: None)

    await chatconfig.config_chat_cmd(client, message)
    keyboard = client.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(button.callback_data == "config_chat toggle verify_enabled" for row in keyboard for button in row)

    query = SimpleNamespace(message=message, from_user=user, data="config_chat toggle verify_enabled",
                            edit_message_reply_markup=AsyncMock())
    await chatconfig.config_chat(client, query)
    assert config.verify_enabled
    query.edit_message_reply_markup.assert_awaited_once()


@pytest.mark.asyncio
async def test_basic_group_middleware_admits_only_config_after_block_check(monkeypatch):
    user_db = SimpleNamespace(is_blocked=False)
    monkeypatch.setattr(before.database, "upsert_user", AsyncMock(return_value=user_db))
    client = SimpleNamespace(me=SimpleNamespace(username="testbot"))
    user = User(id=42, is_bot=False)
    chat = Chat(id=-42, type=ChatType.GROUP, title="Test")
    message = Message(client=client, id=1, from_user=user, chat=chat, text="/config@testbot")
    query = SimpleNamespace(message=message, from_user=user, data="config_chat save",
                            stop_propagation=Message.stop_propagation.__get__(message))
    await before.on_m(client, message)
    await before.on_cb(client, query)
    message.text = "/help"
    with pytest.raises(StopPropagation):
        await before.on_m(client, message)
    message.text = "/config"
    user_db.is_blocked = True
    with pytest.raises(StopPropagation):
        await before.on_m(client, message)
    with pytest.raises(StopPropagation):
        await before.on_cb(client, query)
