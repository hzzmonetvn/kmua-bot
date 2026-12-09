from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kmua.config import app_config
from kmua.plugins.agent import sticker_memory, sticker_vec
from kmua.plugins.agent.tools import send_ops


@pytest.fixture
async def sticker_store(monkeypatch, tmp_path):
    monkeypatch.setattr(sticker_vec, "_DB_PATH", tmp_path / "stickers.db")
    monkeypatch.setattr(sticker_vec, "_INITIALIZED", False)
    monkeypatch.setattr(app_config, "agent_sticker_ttl", 0)
    await sticker_vec.init(dims=2)
    return sticker_vec


@pytest.mark.asyncio
async def test_send_sticker_uses_best_description_if_embedding_fails(
    monkeypatch, sticker_store
):
    await sticker_store.upsert("one", "happy-id", -1001, "A happy excited cat", [0, 1])
    await sticker_store.upsert("two", "sad-id", -1001, "A sad cat", None)
    await sticker_store.upsert("three", "other-id", -1002, "A crying cat", None)
    monkeypatch.setattr(sticker_memory, "embedder", object())
    monkeypatch.setattr(sticker_memory, "get_embedding", AsyncMock(return_value=None))
    client = SimpleNamespace(send_sticker=AsyncMock())
    ctx = SimpleNamespace(deps=SimpleNamespace(
        chat_id=-1001, message=SimpleNamespace(id=42), client=client,
        tools_called_this_turn=set(),
    ))

    assert await send_ops.send_sticker(ctx, "EXCITED CAT") == send_ops.SendResult(True).text()
    client.send_sticker.assert_awaited_once()
    sent = client.send_sticker.await_args.kwargs
    assert sent["sticker"] == "happy-id"
    assert sent["chat_id"] == -1001
    assert sent["reply_parameters"].message_id == 42
    assert ctx.deps.tools_called_this_turn == {"send_sticker"}

    client.send_sticker.reset_mock()
    assert "No matching sticker" in await send_ops.send_sticker(ctx, "crying")
    client.send_sticker.assert_not_awaited()

    monkeypatch.setattr(sticker_memory, "get_embedding", AsyncMock(return_value=[0, 1]))
    assert await send_ops.send_sticker(ctx, "sad") == send_ops.SendResult(True).text()
    assert client.send_sticker.await_args.kwargs["sticker"] == "happy-id"


@pytest.mark.asyncio
async def test_learning_stores_description_without_embedding(monkeypatch, sticker_store):
    monkeypatch.setattr(sticker_memory, "_get_description", AsyncMock(return_value="An angry dog"))
    monkeypatch.setattr(sticker_memory, "get_embedding", AsyncMock(return_value=None))
    client = SimpleNamespace(download_media=AsyncMock(return_value=BytesIO(b"sticker")))
    sticker = SimpleNamespace(
        file_unique_id="dog", file_id="dog-id", is_animated=False, is_video=False
    )

    await sticker_memory._process_sticker(client, sticker, -1001, None)

    assert await sticker_store.search_by_description(-1001, "angry") == (
        "dog-id", "An angry dog"
    )
    assert await sticker_store.search(-1001, [0, 1]) == []


@pytest.mark.asyncio
async def test_metadata_only_upsert_preserves_existing_vector(sticker_store):
    await sticker_store.upsert("one", "original", -1001, "A happy cat", [0, 1])
    await sticker_store.upsert("one", "refreshed", -1001, "A happy cat", None)

    assert await sticker_store.search(-1001, [0, 1], k=1) == [
        ("refreshed", "A happy cat", 0.0)
    ]
