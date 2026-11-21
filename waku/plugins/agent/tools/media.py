import asyncio
import ipaddress
import mimetypes
import os
import re
import socket
import stat
import urllib.parse
from io import BytesIO
from pathlib import Path

import aiohttp
import pyrogram
from pydantic_ai import RunContext

from waku.config import app_config
from waku.logger import logger
from .. import datatype


_MAX_DOCUMENT_SIZE = 50 * 1024 * 1024
_MAX_VIDEO_SIZE = 100 * 1024 * 1024
_MAX_REDIRECTS = 5
_ALLOWED_EXTENSIONS = {
    "photo": {".jpg", ".jpeg", ".png", ".gif", ".webp"},
    "video": {".mp4", ".webm", ".mov"},
}


def _safe_filename(name: str, media_type: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^\w. ()-]", "_", name, flags=re.UNICODE).strip(" .")[:128]
    extension = Path(name).suffix.lower()
    if (
        not name
        or extension in {".env", ".key", ".pem"}
        or (media_type != "document" and extension not in _ALLOWED_EXTENSIONS[media_type])
    ):
        raise ValueError(f"Unsupported {media_type} file type.")
    return name


def _check_media(data: bytes, media_type: str) -> None:
    if media_type == "photo" and not (
        data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    ):
        raise ValueError("Unsupported photo content.")
    if media_type == "video" and not (
        data[4:8] == b"ftyp" or data.startswith(b"\x1a\x45\xdf\xa3")
    ):
        raise ValueError("Unsupported video content.")


def _open_local_file(path_str: str, media_type: str, max_size: int) -> BytesIO:
    root = Path(app_config.agent_upload_dir)
    path = Path(path_str)
    if path.name.startswith(".") or any(part == ".git" for part in path.parts):
        raise PermissionError("Hidden files and repository internals cannot be sent.")
    if not root.is_absolute() or ".." in root.parts or not path.is_absolute() or ".." in path.parts:
        raise PermissionError("Upload paths must be absolute paths inside the upload directory.")
    root_parts = root.parts
    if path.parts[:len(root_parts)] != root_parts or len(path.parts) <= len(root_parts):
        raise PermissionError("File is outside the allowed upload directory.")
    filename = _safe_filename(path.name, media_type)
    if path.name in {"settings.toml", "settings.dev.toml", "passwd", "shadow", "id_rsa", "id_ed25519"}:
        raise PermissionError("Sensitive files cannot be sent.")
    directory_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode):
                raise PermissionError("Upload source must be a regular file.")
            if info.st_size > max_size:
                raise ValueError("File size exceeds upload limit.")
            # Confirm the opened inode, not a re-resolved pathname, remains under the root.
            opened_path = Path(os.readlink(f"/proc/self/fd/{file_fd}")).resolve()
            if not opened_path.is_relative_to(root.resolve()):
                raise PermissionError("File is outside the allowed upload directory.")
            data = os.read(file_fd, max_size + 1)
            if len(data) > max_size:
                raise ValueError("File size exceeds upload limit.")
            _check_media(data, media_type)
            bio = BytesIO(data)
            bio.name = filename
            return bio
        finally:
            os.close(file_fd)
    finally:
        os.close(directory_fd)


def _validate_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Only public HTTP/HTTPS download URLs are allowed.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid download URL port.") from exc
    if port == 0 or "%" in parsed.hostname:
        raise ValueError("Invalid download URL host.")
    host = parsed.hostname.rstrip(".").lower()
    if host == "api.hzzmonet.io.vn":
        raise ValueError("OmniRoute API is not a public download source.")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Private or reserved download addresses are blocked.")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        pass
    else:
        if not address.is_global:
            raise ValueError("Private or reserved download addresses are blocked.")
    return parsed


class _PublicResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict]:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        addresses = {str(ipaddress.ip_address(info[4][0])) for info in infos}
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError("Private or reserved download addresses are blocked.")
        return [
            {"hostname": host, "host": address, "port": port, "family": ipaddress.ip_address(address).version == 6 and socket.AF_INET6 or socket.AF_INET, "proto": 0, "flags": 0}
            for address in addresses
        ]

    async def close(self) -> None:
        pass


async def _fetch_url_data(
    url: str,
    max_size: int = _MAX_DOCUMENT_SIZE,
    timeout_secs: float = 40.0,
    media_type: str = "document",
) -> tuple[bytes, str]:
    """Download through validated, DNS-pinned connections, including every redirect."""
    connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False)
    async with aiohttp.ClientSession(connector=connector, trust_env=False) as session:
        for _ in range(_MAX_REDIRECTS + 1):
            parsed = _validate_url(url)
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=timeout_secs),
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise ValueError("Redirect has no location.")
                    url = urllib.parse.urljoin(url, location)
                    _validate_url(url)
                    continue
                if resp.status != 200:
                    raise ValueError(f"HTTP {resp.status} while downloading.")
                filename = _safe_filename(urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1]), media_type)
                content_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type and content_type != "application/octet-stream":
                    guessed_type = mimetypes.guess_type(filename)[0]
                    if guessed_type and content_type != guessed_type:
                        raise ValueError("Download content type does not match file type.")
                if int(resp.headers.get("Content-Length", "0")) > max_size:
                    raise ValueError("File size exceeds upload limit.")
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > max_size:
                        raise ValueError("File size exceeds upload limit.")
                result = bytes(data)
                _check_media(result, media_type)
                return result, filename
    raise ValueError("Too many download redirects.")


async def send_file(
    ctx: RunContext[datatype.ContextDeps],
    file_source: str,
    file_name: str | None = None,
    caption: str | None = None,
) -> str:
    """Send a document from a public URL or the configured upload directory.

    Args:
        file_source: A public HTTP/HTTPS URL or an absolute path within the upload directory.
        file_name: Optional custom filename to display in Telegram.
        caption: Optional message caption explaining the file.
    """
    if ctx.deps.message is None or ctx.deps.chat_id is None:
        return "Current message context is unavailable."

    try:
        if file_source.startswith(("http://", "https://")):
            data, default_name = await _fetch_url_data(file_source)
            target = BytesIO(data)
            target.name = default_name
        else:
            target = _open_local_file(file_source, "document", _MAX_DOCUMENT_SIZE)
        safe_name = _safe_filename(file_name, "document") if file_name is not None else target.name
        target.name = safe_name
        await ctx.deps.client.send_chat_action(
            chat_id=ctx.deps.chat_id,
            action=pyrogram.enums.ChatAction.UPLOAD_DOCUMENT,
        )
        reply_params = (
            pyrogram.types.ReplyParameters(message_id=ctx.deps.message.id)
            if ctx.deps.message.id else None
        )
        await ctx.deps.client.send_document(
            chat_id=ctx.deps.chat_id,
            document=target,
            file_name=safe_name,
            caption=caption,
            reply_parameters=reply_params,
        )
        return f"File sent successfully to chat: {safe_name}"
    except Exception as e:
        logger.error(f"send_file error: {e}")
        return f"Failed to send file: {e}"


async def send_photo(
    ctx: RunContext[datatype.ContextDeps],
    photo_source: str,
    caption: str | None = None,
) -> str:
    """Send a photo from a public URL or the configured upload directory.

    Args:
        photo_source: A public HTTP/HTTPS URL or an absolute image path within the upload directory.
        caption: Optional message caption.
    """
    if ctx.deps.message is None or ctx.deps.chat_id is None:
        return "Current message context is unavailable."

    try:
        if photo_source.startswith(("http://", "https://")):
            data, name = await _fetch_url_data(photo_source, media_type="photo")
            target = BytesIO(data)
            target.name = name
        else:
            target = _open_local_file(photo_source, "photo", _MAX_DOCUMENT_SIZE)
        await ctx.deps.client.send_chat_action(
            chat_id=ctx.deps.chat_id,
            action=pyrogram.enums.ChatAction.UPLOAD_PHOTO,
        )
        reply_params = (
            pyrogram.types.ReplyParameters(message_id=ctx.deps.message.id)
            if ctx.deps.message.id else None
        )
        await ctx.deps.client.send_photo(
            chat_id=ctx.deps.chat_id,
            photo=target,
            caption=caption,
            reply_parameters=reply_params,
        )
        return "Photo sent successfully to chat."
    except Exception as e:
        logger.error(f"send_photo error: {e}")
        return f"Failed to send photo: {e}"


async def send_video(
    ctx: RunContext[datatype.ContextDeps],
    video_source: str,
    caption: str | None = None,
) -> str:
    """Send a video from a public URL or the configured upload directory.

    Args:
        video_source: A public HTTP/HTTPS URL or an absolute video path within the upload directory.
        caption: Optional message caption.
    """
    if ctx.deps.message is None or ctx.deps.chat_id is None:
        return "Current message context is unavailable."

    try:
        if video_source.startswith(("http://", "https://")):
            data, name = await _fetch_url_data(video_source, max_size=_MAX_VIDEO_SIZE, media_type="video")
            target = BytesIO(data)
            target.name = name
        else:
            target = _open_local_file(video_source, "video", _MAX_VIDEO_SIZE)
        await ctx.deps.client.send_chat_action(
            chat_id=ctx.deps.chat_id,
            action=pyrogram.enums.ChatAction.UPLOAD_VIDEO,
        )
        reply_params = (
            pyrogram.types.ReplyParameters(message_id=ctx.deps.message.id)
            if ctx.deps.message.id else None
        )
        await ctx.deps.client.send_video(
            chat_id=ctx.deps.chat_id,
            video=target,
            caption=caption,
            reply_parameters=reply_params,
        )
        return "Video sent successfully to chat."
    except Exception as e:
        logger.error(f"send_video error: {e}")
        return f"Failed to send video: {e}"


async def generate_video(
    ctx: RunContext[datatype.ContextDeps],
    prompt: str,
    model: str = "veoaifree-web/veo",
    caption: str | None = None,
) -> str:
    """Generate a video via OmniRoute and send its validated download to the chat.

    Args:
        prompt: Detailed description of the video to create.
        model: Video generation model ID (e.g. 'veoaifree-web/veo', 'veo-free/veo').
        caption: Optional caption for the generated video message.
    """
    if ctx.deps.message is None or ctx.deps.chat_id is None:
        return "Current message context is unavailable."
    from .control import _verified_owner

    if not _verified_owner(ctx):
        return "Only the bot owner can access OmniRoute video generation."
    if not app_config.agent_omniroute_api_url:
        return "OmniRoute API is not configured for video generation."

    url = f"{app_config.agent_omniroute_api_url.rstrip('/')}/api/v1/videos/generations"
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if app_config.agent_omniroute_token:
        headers["Authorization"] = f"Bearer {app_config.agent_omniroute_token}"
    payload = {"prompt": prompt, "model": model}

    try:
        await ctx.deps.client.send_chat_action(
            chat_id=ctx.deps.chat_id,
            action=pyrogram.enums.ChatAction.UPLOAD_VIDEO,
        )
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=120),
                allow_redirects=False,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    video_url = None
                    if isinstance(data, dict):
                        if "data" in data and isinstance(data["data"], list) and data["data"]:
                            first = data["data"][0]
                            if isinstance(first, dict):
                                video_url = first.get("url") or first.get("video_url")
                        elif "url" in data:
                            video_url = data["url"]
                    if video_url:
                        v_data, v_name = await _fetch_url_data(video_url, max_size=_MAX_VIDEO_SIZE, media_type="video")
                        bio = BytesIO(v_data)
                        bio.name = v_name
                        reply_params = (
                            pyrogram.types.ReplyParameters(message_id=ctx.deps.message.id)
                            if ctx.deps.message.id else None
                        )
                        await ctx.deps.client.send_video(
                            chat_id=ctx.deps.chat_id,
                            video=bio,
                            caption=caption or f"Generated video: {prompt[:100]}",
                            reply_parameters=reply_params,
                        )
                        return f"Video generated and sent successfully using {model}."
                    return f"Video generation succeeded but no download URL was returned: {data}"
                err_txt = await resp.text()
                logger.warning(f"generate_video upstream error (HTTP {resp.status}): {err_txt}")
                return (
                    f"Video generation provider '{model}' returned HTTP {resp.status}: {err_txt[:200]}. "
                    "The upstream video service may be temporarily unavailable or require another model."
                )
    except Exception as e:
        logger.error(f"generate_video error: {e}")
        return f"Video generation failed: {e}"


__all__ = [
    "send_file",
    "send_photo",
    "send_video",
    "generate_video",
]
