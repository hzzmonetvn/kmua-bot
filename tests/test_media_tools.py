import socket
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from waku.plugins.agent.tools.media import (
    _PublicResolver,
    _fetch_url_data,
    _open_local_file,
    _safe_filename,
    _validate_url,
    generate_video,
    send_file,
    send_photo,
    send_video,
)


def _ctx():
    ctx = MagicMock()
    ctx.deps.client.send_chat_action = AsyncMock()
    ctx.deps.client.send_document = AsyncMock()
    ctx.deps.client.send_photo = AsyncMock()
    ctx.deps.client.send_video = AsyncMock()
    ctx.deps.message.id = 12345
    ctx.deps.message.from_user.id = 5523842976
    ctx.deps.message.from_user.is_bot = False
    ctx.deps.message.sender_chat = None
    ctx.deps.user_id = 5523842976
    ctx.deps.is_guest_mode = False
    ctx.deps.callback_user = None
    ctx.deps.chat_id = 99999
    return ctx


def test_local_upload_boundary(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    safe = root / "sample.txt"
    safe.write_bytes(b"hello")
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret")
    link = root / "linked.txt"
    link.symlink_to(outside)
    subdir = root / "nested"
    subdir.symlink_to(tmp_path, target_is_directory=True)

    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", root):
        assert _open_local_file(str(safe), "document", 1024).read() == b"hello"
        for path in (str(outside), str(link), str(subdir / "secret.txt"), str(root / ".." / "secret.txt")):
            with pytest.raises((PermissionError, OSError)):
                _open_local_file(path, "document", 1024)
        with pytest.raises(ValueError, match="size"):
            _open_local_file(str(safe), "document", 4)
        with pytest.raises((PermissionError, OSError)):
            _open_local_file(str(root), "document", 1024)


def test_reject_unsafe_upload_content_and_names(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    (root / "bad.jpg").write_bytes(b"not-an-image")
    (root / "bad.mp4").write_bytes(b"not-a-video")
    (root / "script.py").write_bytes(b"print('test')")
    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", root):
        with pytest.raises(ValueError, match="photo content"):
            _open_local_file(str(root / "bad.jpg"), "photo", 1024)
        with pytest.raises(ValueError, match="video content"):
            _open_local_file(str(root / "bad.mp4"), "video", 1024)
        assert _open_local_file(str(root / "script.py"), "document", 1024).read() == b"print('test')"
    assert _safe_filename("../../report.pdf", "document") == "report.pdf"
    with pytest.raises(ValueError, match="file type"):
        _safe_filename("../evil.key", "document")


@pytest.mark.asyncio
async def test_send_file_local_safe(tmp_path):
    safe_file = tmp_path / "sample.txt"
    safe_file.write_text("hello world safe content")
    ctx = _ctx()
    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", tmp_path):
        result = await send_file(ctx, str(safe_file), file_name="../safe.txt", caption="My safe file")
    assert "File sent successfully" in result
    kwargs = ctx.deps.client.send_document.await_args.kwargs
    assert kwargs["document"].read() == b"hello world safe content"
    assert kwargs["file_name"] == "safe.txt"


@pytest.mark.asyncio
async def test_send_file_rejects_outside_directory(tmp_path):
    root = tmp_path / "exports"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("private")
    ctx = _ctx()
    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", root):
        result = await send_file(ctx, str(outside))
    assert "Failed to send file" in result
    ctx.deps.client.send_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_photo_local_safe(tmp_path):
    safe_img = tmp_path / "test.jpg"
    safe_img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 20)
    ctx = _ctx()
    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", tmp_path):
        result = await send_photo(ctx, str(safe_img), caption="Test image")
    assert "Photo sent successfully" in result
    assert isinstance(ctx.deps.client.send_photo.await_args.kwargs["photo"], BytesIO)


@pytest.mark.asyncio
async def test_send_video_local_safe(tmp_path):
    safe_video = tmp_path / "clip.mp4"
    safe_video.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20)
    ctx = _ctx()
    with patch("waku.plugins.agent.tools.media.app_config.agent_upload_dir", tmp_path):
        result = await send_video(ctx, str(safe_video))
    assert "Video sent successfully" in result
    assert isinstance(ctx.deps.client.send_video.await_args.kwargs["video"], BytesIO)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://localhost/a.jpg", "http://127.0.0.1/a.jpg",
    "https://[::1]/a.jpg", "http://169.254.169.254/latest/meta-data/a.jpg",
    "http://user:pass@public.example/a.jpg", "http://[fe80::1%25eth0]/a.jpg",
    "https://api.hzzmonet.io.vn/api/models",
])
def test_url_guard_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        _validate_url(url)


@pytest.mark.asyncio
async def test_dns_resolver_rejects_mixed_public_and_private():
    loop = MagicMock()
    loop.getaddrinfo = AsyncMock(return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
    ])
    with patch("waku.plugins.agent.tools.media.asyncio.get_running_loop", return_value=loop):
        with pytest.raises(ValueError, match="Private"):
            await _PublicResolver().resolve("example.com", 443)
        loop.getaddrinfo.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        result = await _PublicResolver().resolve("example.com", 443)
    assert result[0]["host"] == "8.8.8.8"


@pytest.mark.asyncio
async def test_fetch_url_rejects_private_redirect_without_following():
    redirect = MagicMock()
    redirect.status = 302
    redirect.headers = {"Location": "http://127.0.0.1/secret.jpg"}
    redirect.__aenter__.return_value = redirect
    session = MagicMock()
    session.get = MagicMock(return_value=redirect)
    session.__aenter__.return_value = session
    with patch("waku.plugins.agent.tools.media.aiohttp.ClientSession", return_value=session):
        with pytest.raises(ValueError, match="Private"):
            await _fetch_url_data("https://example.com/image.jpg", media_type="photo")
    assert session.get.call_count == 1
    assert session.get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_fetch_url_rejects_oversize_stream():
    response = MagicMock()
    response.status = 200
    response.headers = {"Content-Type": "image/jpeg"}
    response.__aenter__.return_value = response

    async def chunks(_):
        yield b"\xff\xd8\xff" + b"X" * 20

    response.content.iter_chunked = chunks
    session = MagicMock()
    session.get = MagicMock(return_value=response)
    session.__aenter__.return_value = session
    with patch("waku.plugins.agent.tools.media.aiohttp.ClientSession", return_value=session):
        with pytest.raises(ValueError, match="size"):
            await _fetch_url_data("https://example.com/image.jpg", max_size=8, media_type="photo")


@pytest.mark.asyncio
async def test_generate_video_omniroute():
    ctx = _ctx()
    with patch("waku.plugins.agent.tools.media.app_config") as mock_cfg:
        mock_cfg.agent_omniroute_api_url = "https://api.test.example"
        mock_cfg.agent_omniroute_token = "test-token"
        with patch("aiohttp.ClientSession.post") as mock_post, \
             patch("waku.plugins.agent.tools.media._fetch_url_data", AsyncMock(return_value=(b"fake_video_data", "test.mp4"))) as fetch:
            response = AsyncMock()
            response.status = 200
            response.json = AsyncMock(return_value={"data": [{"url": "https://video.example/1.mp4"}]})
            mock_post.return_value.__aenter__.return_value = response
            result = await generate_video(ctx, prompt="a cute cat running", model="veoaifree-web/veo")
    assert "Video generated and sent successfully" in result
    fetch.assert_awaited_once_with("https://video.example/1.mp4", max_size=100 * 1024 * 1024, media_type="video")
    ctx.deps.client.send_video.assert_awaited_once()


@pytest.mark.asyncio
async def test_video_generation_requires_verified_owner_before_network():
    for user_id, sender_chat in ((123, None), (5523842976, object())):
        ctx = _ctx()
        ctx.deps.user_id = user_id
        ctx.deps.message.sender_chat = sender_chat
        with patch("waku.plugins.agent.tools.media.aiohttp.ClientSession") as session:
            result = await generate_video(ctx, "a cat")
        assert "Only the bot owner" in result
        session.assert_not_called()


@pytest.mark.asyncio
async def test_nine_router_owner_permission_guard():
    from waku.plugins.agent.tools.nine_router import nine_router_chat, nine_router_models
    from waku.plugins.agent.tools.prepare import prepare_nine_router_tools

    deps_non_owner = MagicMock()
    deps_non_owner.user_id = 123456789
    deps_non_owner.message.from_user.id = 123456789
    deps_non_owner.message.from_user.is_bot = False
    deps_non_owner.message.sender_chat = None
    deps_non_owner.is_guest_mode = False
    deps_non_owner.callback_user = None
    ctx_non_owner = MagicMock()
    ctx_non_owner.deps = deps_non_owner
    deps_owner = MagicMock()
    deps_owner.user_id = 5523842976
    deps_owner.message.from_user.id = 5523842976
    deps_owner.message.from_user.is_bot = False
    deps_owner.message.sender_chat = None
    deps_owner.is_guest_mode = False
    deps_owner.callback_user = None
    ctx_owner = MagicMock()
    ctx_owner.deps = deps_owner

    refusal = await nine_router_models(ctx_non_owner)
    assert "Từ chối quyền" in refusal
    refusal = await nine_router_chat(ctx_non_owner, model="cx/gpt-6-luna", prompt="hi")
    assert "Từ chối quyền" in refusal

    tool_def = MagicMock()
    with patch("waku.plugins.agent.tools.prepare.app_config") as mock_cfg:
        mock_cfg.agent_9router_api_url = "http://localhost:20128"
        mock_cfg.owners = [5523842976]
        assert await prepare_nine_router_tools(ctx_non_owner, tool_def) is None
        assert await prepare_nine_router_tools(ctx_owner, tool_def) is tool_def
