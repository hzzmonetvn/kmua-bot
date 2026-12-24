import asyncio
import base64
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.resolver import DefaultResolver

from kmua.config import app_config
from kmua.plugins.agent.tools import sticker_pack as tool
from kmua.services import sticker_pack_sources as sources
from kmua.services import sticker_packs as service


@pytest.mark.asyncio
async def test_drive_folder_lists_pages_and_subfolders(monkeypatch):
    async def get(_session, url, _limit, *, params, headers):
        assert url == "https://www.googleapis.com/drive/v3/files"
        assert headers["X-Goog-Api-Key"] == "test"
        if params["q"].startswith("'root'") and not params.get("pageToken"):
            assert headers["X-Goog-Drive-Resource-Keys"] == "root/resource"
            return json.dumps({"nextPageToken": "more", "files": [
                {"id": "child", "name": "nested", "mimeType": "application/vnd.google-apps.folder"},
            ]}).encode()
        return json.dumps({"files": [{"id": "gif", "name": "cat.gif", "mimeType": "image/gif"}]}).encode()

    monkeypatch.setattr(sources, "_get", get)
    result = await sources.expand_source(None, "https://drive.google.com/drive/folders/root?resourcekey=resource", "test")
    assert result and all(name == "cat.gif" and url.endswith("id=gif") for name, url in result)
    with pytest.raises(sources.SourceError, match="api_key"):
        await sources.expand_source(None, "https://drive.google.com/drive/folders/root", "")


@pytest.mark.asyncio
async def test_github_folder_filters_on_directory_and_uses_requested_ref(monkeypatch):
    leaves = [
        {"path": "my gifs/sub/a.GIF", "type": "blob"},
        {"path": "my gifs/b.gif", "type": "blob", "mode": "120000"},
        {"path": "my gifs2/c.gif", "type": "blob"},
    ]
    fetch = AsyncMock(return_value=json.dumps({"sha": "tree123", "tree": leaves}).encode())
    monkeypatch.setattr(sources, "_get", fetch)
    assert await sources.expand_source(None, "https://github.com/x/y/tree/main/my%20gifs", "") == [
        ("a.GIF", "https://raw.githubusercontent.com/x/y/main/my%20gifs/sub/a.GIF"),
    ]
    assert await sources.expand_source(None, "https://github.com/x/y/blob/main/my%20gifs/a.gif", "") == [
        ("a.gif", "https://raw.githubusercontent.com/x/y/main/my%20gifs/a.gif"),
    ]


@pytest.mark.asyncio
async def test_non_public_sources_are_rejected_by_url_and_connector(monkeypatch):
    with pytest.raises(sources.SourceError):
        await sources.expand_source(None, "https://127.0.0.1/file.gif", "")
    monkeypatch.setattr(DefaultResolver, "resolve", AsyncMock(return_value=[{"host": "127.0.0.1"}]))
    resolver = sources.PublicResolver()
    try:
        with pytest.raises(sources.SourceError):
            await resolver.resolve("example.invalid")
    finally:
        await resolver.close()


@pytest.mark.asyncio
async def test_convert_gif_with_real_ffmpeg(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are not installed")
    gif = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    converted = await service.convert_gif(gif)
    assert converted.startswith(b"\x1a\x45\xdf\xa3")
    assert len(converted) <= service.MAX_VIDEO_BYTES
    output = tmp_path / "sticker.webm"
    output.write_bytes(converted)
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(output),
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    assert proc.returncode == 0
    info = json.loads(stdout)
    [stream] = info["streams"]
    assert (stream["codec_name"], stream["width"], stream["height"]) == ("vp9", 512, 512)
    assert float(info["format"]["duration"]) <= 3
    with pytest.raises(service.PackError, match="GIF"):
        await service.convert_gif(b"<html>not media</html>")


@pytest.fixture
def pack_ctx(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "packs.db")
    monkeypatch.setattr(app_config, "owners", [1])
    monkeypatch.setattr(app_config, "agent_sticker_pack_allowed_users", [2, 3])
    url = "https://github.com/test/example/tree/main/gifs"
    chat = SimpleNamespace(id=100)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=2, is_bot=False), sender_chat=None,
        text=f"tạo pack từ {url}", caption=None, entities=None, caption_entities=None,
        chat=chat, reply_to_message=None, reply_text=AsyncMock(return_value=SimpleNamespace(id=9)),
    )
    deps = SimpleNamespace(message=message, is_guest_mode=False, callback_user=None, user_id=2,
                           chat_id=100, client=SimpleNamespace(me=SimpleNamespace(username="TestBot")))
    api = SimpleNamespace(call=AsyncMock(return_value=True), upload=AsyncMock(return_value={"sticker": "uploaded"}))
    monkeypatch.setattr(tool, "TelegramPacks", lambda _: api)
    return SimpleNamespace(deps=deps), url, api


@pytest.mark.asyncio
async def test_partial_create_and_persistent_edit_by_owner_only(pack_ctx, monkeypatch):
    ctx, url, api = pack_ctx
    monkeypatch.setattr(sources, "expand_source", AsyncMock(return_value=[("bad.gif", "bad"), ("ok.gif", "ok")]))
    monkeypatch.setattr(sources, "download_gif", AsyncMock(side_effect=[b"bad", b"ok"]))
    monkeypatch.setattr(tool, "convert_gif", AsyncMock(side_effect=[service.PackError("not GIF"), b"video"]))

    output = await tool.sticker_pack(ctx, "create", title="Cats", urls=[url])
    assert "Đã thêm 1 sticker" in output and "bad.gif" in output
    method, params = api.call.await_args.args
    assert method == "createNewStickerSet" and params["user_id"] == 2
    name = params["name"]
    assert name.endswith("_by_TestBot")
    assert output == f"Đã thêm 1 sticker: https://t.me/addstickers/{name}\nBỏ qua 1 mục:\nbad.gif: not GIF"
    assert await service.packs(2) == [name]
    await tool.sticker_pack(ctx, "rename", pack=name, title="Dogs")
    api.call.assert_awaited_with("setStickerSetTitle", {"name": name, "title": "Dogs"})
    api.call.reset_mock()
    ctx.deps.message.from_user.id = ctx.deps.user_id = 3
    assert "Không tìm thấy" in await tool.sticker_pack(ctx, "rename", pack=name, title="Not mine")
    api.call.assert_not_awaited()
    ctx.deps.message.from_user.id = ctx.deps.user_id = 4
    assert "chưa được cấp quyền" in await tool.sticker_pack(ctx, "list")


@pytest.mark.asyncio
async def test_existing_pack_add_replace_and_move(pack_ctx, monkeypatch):
    ctx, url, api = pack_ctx
    name = "example_by_TestBot"
    await service.packs(2, save=name)
    api.call.return_value = {"stickers": [{"file_id": "first"}, {"file_id": "second"}]}
    monkeypatch.setattr(sources, "expand_source", AsyncMock(return_value=[("one.gif", "one")]))
    monkeypatch.setattr(sources, "download_gif", AsyncMock(return_value=b"gif"))
    monkeypatch.setattr(tool, "convert_gif", AsyncMock(return_value=b"webm"))

    assert "Đã thêm 1" in await tool.sticker_pack(ctx, "add", pack=name, urls=[url])
    api.call.assert_awaited_with("addStickerToSet", {"name": name, "user_id": 2, "sticker": {"sticker": "uploaded"}})
    assert "Đã thay sticker 2" in await tool.sticker_pack(ctx, "replace", pack=name, position=2, urls=[url])
    api.call.assert_awaited_with("replaceStickerInSet", {
        "name": name, "user_id": 2, "old_sticker": "second", "sticker": {"sticker": "uploaded"},
    })
    assert "Đã chuyển sticker 2" in await tool.sticker_pack(ctx, "move", pack=name, position=2, new_position=1)
    api.call.assert_awaited_with("setStickerPositionInSet", {"sticker": "second", "position": 0})


@pytest.mark.asyncio
async def test_model_cannot_download_link_not_supplied_by_requester(pack_ctx, monkeypatch):
    ctx, _, api = pack_ctx
    expand = AsyncMock()
    monkeypatch.setattr(sources, "expand_source", expand)
    result = await tool.sticker_pack(ctx, "create", title="Cats", urls=["https://example.org/unrequested.gif"])
    assert "link nguồn" in result
    expand.assert_not_awaited()
    api.upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_remove_requires_requester_and_original_confirmation_message(pack_ctx, monkeypatch):
    ctx, _, api = pack_ctx
    monkeypatch.setattr(tool, "_pending", {})
    name = "example_by_TestBot"
    await service.packs(2, save=name)
    api.call.return_value = {"stickers": [{"file_id": "old"}]}
    assert "chưa bị xóa" in await tool.sticker_pack(ctx, "remove", pack=name, position=1)
    markup = ctx.deps.message.reply_text.await_args.kwargs["reply_markup"]
    data = markup.inline_keyboard[0][0].callback_data
    query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=3, is_bot=False), answer=AsyncMock(),
                            message=SimpleNamespace(id=9, chat=ctx.deps.message.chat, edit_text=AsyncMock()))
    await tool.confirm_sticker_removal(None, query)
    assert api.call.await_count == 1
    query.from_user.id, query.message.id = 2, 10
    await tool.confirm_sticker_removal(None, query)
    assert api.call.await_count == 1
    query.message.id = 9
    await tool.confirm_sticker_removal(None, query)
    api.call.assert_awaited_with("deleteStickerFromSet", {"sticker": "old"})
    await tool.confirm_sticker_removal(None, query)
    assert api.call.await_count == 2
