"""Upload a file to a public host when Telegram will not carry it.

Telegram bots can send at most ~50 MB, so a bigger file has to travel as a
link. Two keyless hosts are used: catbox for anything it accepts (fast CDN),
gofile as the fallback for the rest.

Both hosts are third-party services. The file leaves the machine and becomes
reachable by whoever knows the URL, so callers must only upload what the user
asked to send.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlparse

import aiohttp

from kmua.logger import logger

__all__ = ["UploadError", "upload_file", "UPLOAD_THRESHOLD_BYTES"]

# Bot API caps outgoing bot uploads at 50 MB; above that, send a link instead.
UPLOAD_THRESHOLD_BYTES = 50 * 1024 * 1024

_CATBOX_MAX_BYTES = 200 * 1024 * 1024
_CATBOX_URL = "https://catbox.moe/user/api.php"
_GOFILE_SERVER_URL = "https://api.gofile.io/servers"
_GOFILE_UPLOAD_URL = "https://{server}.gofile.io/contents/uploadfile"

# Extensions catbox refuses; gofile takes them.
_CATBOX_BLOCKED = {
    ".exe", ".scr", ".cpl", ".doc*", ".jar", ".msi", ".bat", ".cmd",
    ".com", ".pif", ".vb", ".vbs", ".js", ".jse", ".ws", ".wsf", ".wsh",
    ".ps1", ".ps2", ".psc1", ".psc2", ".msh", ".msh1", ".msh2", ".mshxml",
    ".msh1xml", ".msh2xml", ".scf", ".lnk", ".inf", ".reg", ".dll", ".xhtml",
    ".htm", ".html",
}

_TIMEOUT = aiohttp.ClientTimeout(total=300, connect=30)


class UploadError(RuntimeError):
    """Neither host accepted the file."""


def _suffix(name: str) -> str:
    lowered = name.lower()
    return lowered[lowered.rfind(".") :] if "." in lowered else ""


async def _upload_catbox(name: str, data: bytes, session: aiohttp.ClientSession) -> str:
    form = aiohttp.FormData()
    form.add_field("reqtype", "fileupload")
    form.add_field("fileToUpload", data, filename=name, content_type="application/octet-stream")
    async with session.post(_CATBOX_URL, data=form) as resp:
        body = (await resp.text()).strip()
        if resp.status != 200 or not body.startswith("http"):
            raise UploadError(f"catbox HTTP {resp.status}: {body[:200]}")
        return body


async def _upload_gofile(name: str, data: bytes, session: aiohttp.ClientSession) -> str:
    async with session.get(_GOFILE_SERVER_URL) as resp:
        payload = await resp.json(content_type=None)
    servers = (payload or {}).get("data", {}).get("servers") or []
    if not servers:
        raise UploadError(f"gofile: no server returned ({str(payload)[:200]})")
    form = aiohttp.FormData()
    form.add_field("file", data, filename=name, content_type="application/octet-stream")
    url = _GOFILE_UPLOAD_URL.format(server=servers[0]["name"])
    async with session.post(url, data=form) as resp:
        payload = await resp.json(content_type=None)
    data_obj = (payload or {}).get("data") or {}
    link = data_obj.get("downloadPage")
    if not link:
        status = (payload or {}).get("status", "?")
        raise UploadError(f"gofile status {status}: {str(payload)[:200]}")
    return link


async def upload_file(name: str, data: bytes) -> tuple[str, str]:
    """Upload data under name; return (public URL, host name).

    Raises UploadError when every host refuses it.
    """
    if not data:
        raise UploadError("empty file")
    suffix = _suffix(name)
    errors: list[str] = []
    async with aiohttp.ClientSession(timeout=_TIMEOUT) as session:
        if suffix not in _CATBOX_BLOCKED and len(data) <= _CATBOX_MAX_BYTES:
            try:
                url = await _upload_catbox(name, data, session)
                logger.info(f"Uploaded {name} ({len(data)} bytes) to catbox")
                return url, "catbox"
            except Exception as e:
                errors.append(f"catbox: {e.__class__.__name__}: {e}")
                logger.warning(f"catbox upload failed for {name}: {e}")
        try:
            url = await _upload_gofile(name, data, session)
            logger.info(f"Uploaded {name} ({len(data)} bytes) to gofile")
            return url, "gofile"
        except Exception as e:
            errors.append(f"gofile: {e.__class__.__name__}: {e}")
            logger.warning(f"gofile upload failed for {name}: {e}")
    raise UploadError("; ".join(errors) or "no host available")


def looks_like_file_url(value: str) -> bool:
    """True for an http(s) URL that points at a file, not a page."""
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        return False
    return bool(_suffix(parsed.path))
