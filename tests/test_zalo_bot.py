from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from waku.config import app_config
from waku.zalobot import get_zalo_runtime_status, start_zalo_bot, stop_zalo_bot
from waku.zalobot.client import WakuZaloClient
from waku.zalobot.handlers import _matches_zalo_keyword, handle_zalo_message
from waku.zalobot.models import ZaloContextDeps
from waku.zalobot.utilities import parse_zalo_cookie
from waku.zalobot.zlapi._objects import DefaultMunch, MessageObject, User
from waku.zalobot.zlapi.models import Message, ThreadType


def test_default_munch_from_dict_and_to_dict():
    raw_data = {
        "msgId": "12345",
        "content": "Xin chào",
        "nested": {"key1": "val1", "elements": [{"id": 1}, {"id": 2}]},
    }
    obj = MessageObject.fromDict(raw_data)
    assert obj.msgId == "12345"
    assert obj.content == "Xin chào"
    assert obj.nested.key1 == "val1"
    assert obj.nested.elements[0].id == 1

    dumped = obj.toDict()
    assert dumped["msgId"] == "12345"
    assert dumped["nested"]["key1"] == "val1"
    assert dumped["nested"]["elements"][1]["id"] == 2


def test_parse_zalo_cookie():
    # Empty cases
    assert parse_zalo_cookie("") == {}
    assert parse_zalo_cookie(None) == {}
    assert parse_zalo_cookie({}) == {}

    # Dict input
    assert parse_zalo_cookie({"zpw_sek": "sec123", "_zlang": "vn"}) == {
        "zpw_sek": "sec123",
        "_zlang": "vn",
    }

    # JSON input
    json_cookie = '{"zpw_sek": "sec456", "zpsid": "sid789"}'
    assert parse_zalo_cookie(json_cookie) == {
        "zpw_sek": "sec456",
        "zpsid": "sid789",
    }

    # Standard HTTP Cookie header string
    http_cookie = "zpw_sek=sec_abc; _zlang=vn; zpsid=sid_xyz"
    parsed = parse_zalo_cookie(http_cookie)
    assert parsed.get("zpw_sek") == "sec_abc"
    assert parsed.get("_zlang") == "vn"
    assert parsed.get("zpsid") == "sid_xyz"


def test_matches_zalo_keyword():
    with patch.object(app_config, "zalo_keywords", ["waku", "bot"]):
        assert _matches_zalo_keyword("Chào waku, bạn khỏe không?") is True
        assert _matches_zalo_keyword("Alo BOT ơi") is True
        assert _matches_zalo_keyword("Hôm nay trời đẹp quá") is False


@pytest.mark.asyncio
async def test_handle_zalo_message_ignore_self():
    mock_client = MagicMock()
    mock_client.uid = "123456"

    # Message from bot itself
    await handle_zalo_message(
        client=mock_client,
        mid="m1",
        author_id="123456",
        message="Hello",
        message_object=None,
        thread_id="thread1",
        thread_type=ThreadType.USER,
    )
    mock_client.replyMessage.assert_not_called()


@pytest.mark.asyncio
async def test_handle_zalo_message_user_dm_triggers():
    mock_client = MagicMock()
    mock_client.uid = "999999"
    mock_client.replyMessage = AsyncMock()
    mock_client.setTyping = AsyncMock()

    mock_agent = MagicMock()
    mock_res = MagicMock()
    mock_res.data = "Waku chào bạn nha!"
    mock_agent.run = AsyncMock(return_value=mock_res)

    with patch("waku.zalobot.state.zalo_agent", mock_agent):
        await handle_zalo_message(
            client=mock_client,
            mid="m2",
            author_id="111222",
            message="Xin chào",
            message_object=MagicMock(),
            thread_id="111222",
            thread_type=ThreadType.USER,
        )

        mock_agent.run.assert_awaited_once()
        mock_client.replyMessage.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_zalo_message_group_requires_keyword():
    mock_client = MagicMock()
    mock_client.uid = "999999"
    mock_client.replyMessage = AsyncMock()

    mock_agent = MagicMock()
    mock_agent.run = AsyncMock()

    with (
        patch("waku.zalobot.state.zalo_agent", mock_agent),
        patch.object(app_config, "zalo_keywords", ["waku"]),
    ):
        # Without keyword in group
        await handle_zalo_message(
            client=mock_client,
            mid="m3",
            author_id="111222",
            message="Tin nhắn thường trong nhóm",
            message_object=MagicMock(),
            thread_id="g100",
            thread_type=ThreadType.GROUP,
        )
        mock_agent.run.assert_not_called()
        mock_client.replyMessage.assert_not_called()

        # With keyword in group
        mock_res = MagicMock()
        mock_res.data = "Dạ Waku nghe nè!"
        mock_agent.run = AsyncMock(return_value=mock_res)

        await handle_zalo_message(
            client=mock_client,
            mid="m4",
            author_id="111222",
            message="waku ơi giúp mình với",
            message_object=MagicMock(),
            thread_id="g100",
            thread_type=ThreadType.GROUP,
        )
        mock_agent.run.assert_awaited_once()
        mock_client.replyMessage.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_zalo_message_group_allowlist_blocked():
    mock_client = MagicMock()
    mock_client.uid = "999999"
    mock_client.replyMessage = AsyncMock()

    mock_agent = MagicMock()
    mock_agent.run = AsyncMock()

    with (
        patch("waku.zalobot.state.zalo_agent", mock_agent),
        patch.object(app_config, "zalo_keywords", ["waku"]),
        patch.object(app_config, "zalo_group_allowlist", ["allowed_group_1"]),
    ):
        await handle_zalo_message(
            client=mock_client,
            mid="m5",
            author_id="111222",
            message="waku ơi",
            message_object=MagicMock(),
            thread_id="blocked_group_2",
            thread_type=ThreadType.GROUP,
        )
        mock_agent.run.assert_not_called()
        mock_client.replyMessage.assert_not_called()


@pytest.mark.asyncio
async def test_handle_zalo_message_group_allowlist_allowed():
    mock_client = MagicMock()
    mock_client.uid = "999999"
    mock_client.replyMessage = AsyncMock()

    mock_agent = MagicMock()
    mock_res = MagicMock()
    mock_res.data = "Dạ Waku nghe nè!"
    mock_agent.run = AsyncMock(return_value=mock_res)

    with (
        patch("waku.zalobot.state.zalo_agent", mock_agent),
        patch.object(app_config, "zalo_keywords", ["waku"]),
        patch.object(app_config, "zalo_group_allowlist", ["allowed_group_1"]),
    ):
        await handle_zalo_message(
            client=mock_client,
            mid="m6",
            author_id="111222",
            message="waku ơi",
            message_object=MagicMock(),
            thread_id="allowed_group_1",
            thread_type=ThreadType.GROUP,
        )
        mock_agent.run.assert_awaited_once()
        mock_client.replyMessage.assert_awaited_once()


@pytest.mark.asyncio
async def test_client_on_message_non_blocking_task():
    client = WakuZaloClient(imei="test_imei", session_cookies={"zpw_sek": "k"})
    with patch.object(client, "_safe_handle_message", new_callable=AsyncMock) as mock_handle:
        await client.onMessage(
            mid="m99",
            author_id="123",
            message="waku",
            message_object=MagicMock(),
            thread_id="t1",
            thread_type=ThreadType.USER,
        )
        # Give event loop a cycle to run the spawned task
        await asyncio.sleep(0.01)
        mock_handle.assert_awaited_once()


@pytest.mark.asyncio
async def test_zalo_lifecycle_disabled():
    with patch.object(app_config, "zalo_enabled", False):
        await start_zalo_bot()
        assert get_zalo_runtime_status() == "stopped"
        await stop_zalo_bot()
        assert get_zalo_runtime_status() == "stopped"
