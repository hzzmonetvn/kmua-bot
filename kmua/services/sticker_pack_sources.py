"""Expand public GIF links and download them without reaching private addresses."""

import asyncio
import ipaddress
import json
import re
import socket
from collections import deque
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import aiohttp
from aiohttp.resolver import DefaultResolver

MAX_STICKERS = 120
MAX_GIF_BYTES = 16 * 1024 * 1024


class SourceError(ValueError):
    pass


class PublicResolver(DefaultResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        addresses = await super().resolve(host, port, family)
        if not addresses or any(not ipaddress.ip_address(a["host"].split("%")[0]).is_global for a in addresses):
            raise SourceError("Địa chỉ tải file không phải địa chỉ công khai.")
        return addresses


def public_session() -> aiohttp.ClientSession:
    # The checked DNS results are the addresses the connector will actually use.
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=PublicResolver()),
        timeout=aiohttp.ClientTimeout(total=15),
    )


def _url(url: str):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
        raise SourceError("Chỉ hỗ trợ link HTTPS công khai.")
    try:
        address = ipaddress.ip_address(parsed.hostname.split("%")[0])
    except ValueError:
        return parsed
    if not address.is_global:
        raise SourceError("Địa chỉ tải file không phải địa chỉ công khai.")
    return parsed


async def _get(session, url, limit, *, params=None, headers=None):
    async with asyncio.timeout(20):
        for _ in range(6):
            _url(url)
            async with session.get(url, params=params, headers=headers, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308) and not headers:
                    location = response.headers.get("Location")
                    if not location:
                        break
                    url, params = urljoin(str(response.url), location), None
                    continue
                if response.status != 200:
                    raise SourceError(f"Không đọc được nguồn (HTTP {response.status}).")
                if response.content_length is not None and response.content_length > limit:
                    raise SourceError("File vượt giới hạn dung lượng.")
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(data) + len(chunk) > limit:
                        raise SourceError("File vượt giới hạn dung lượng.")
                    data.extend(chunk)
                return bytes(data)
    raise SourceError("Nguồn chuyển hướng quá nhiều lần.")


async def download_gif(session, url: str) -> bytes:
    return await _get(session, url, MAX_GIF_BYTES)


def _drive_file(file_id, resource_key=None):
    url = f"https://drive.google.com/uc?export=download&id={quote(file_id, safe='')}"
    return f"{url}&resourcekey={quote(resource_key, safe='')}" if resource_key else url


async def _drive_folder(session, folder_id, resource_key, key):
    if not key:
        raise SourceError("Thư mục Drive cần cấu hình agent_sticker_drive_api_key.")
    queue = deque([(folder_id, resource_key)])
    visited = set()
    files = []
    for _ in range(24):
        if not queue or len(files) > MAX_STICKERS:
            break
        current, resource_key = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        if not re.fullmatch(r"[\w-]+", current, re.ASCII):
            raise SourceError("ID thư mục Drive không hợp lệ.")
        headers = {"X-Goog-Api-Key": key}
        if resource_key:
            headers["X-Goog-Drive-Resource-Keys"] = f"{current}/{resource_key}"
        params = {
            "q": f"'{current}' in parents and trashed = false and (mimeType = 'image/gif' or mimeType = 'application/vnd.google-apps.folder')",
            "fields": "nextPageToken,files(id,name,mimeType,resourceKey)",
            "pageSize": 200, "orderBy": "name",
        }
        for _ in range(4):
            data = json.loads(await _get(session, "https://www.googleapis.com/drive/v3/files", 512_000, params=params, headers=headers))
            for item in data.get("files", []):
                resource = item.get("resourceKey")
                if item["mimeType"] == "application/vnd.google-apps.folder":
                    queue.append((item["id"], resource))
                else:
                    files.append((item["name"], _drive_file(item["id"], resource)))
            page = data.get("nextPageToken")
            if not page or len(files) > MAX_STICKERS:
                break
            params["pageToken"] = page
        if page and len(files) <= MAX_STICKERS:
            raise SourceError("Thư mục Drive quá lớn; hãy gửi thư mục con.")
    if queue and len(files) <= MAX_STICKERS:
        raise SourceError("Thư mục Drive có quá nhiều thư mục con.")
    return files


async def _github_folder(session, parts):
    owner, repo, *rest = parts
    api = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/trees/"
    if rest:
        if len(rest) < 2 or rest[0] not in {"tree", "blob"}:
            raise SourceError("Dùng link repo, thư mục GitHub (tree) hoặc link file (blob).")
        kind, ref, *path = rest
        path = [unquote(part) for part in path]
        if kind == "blob":
            raw = "/".join([quote(owner, safe=""), quote(repo, safe=""), quote(unquote(ref), safe=""),
                            *(quote(part, safe="") for part in path)])
            return [(path[-1], f"https://raw.githubusercontent.com/{raw}")] if path else []
    else:
        ref, path = "HEAD", []
    encoded_path = "/".join(path)
    prefix = encoded_path.rstrip("/") + "/" if encoded_path else ""
    ref = quote(unquote(ref), safe="")
    tree = json.loads(await _get(session, api + ref, 4 * 1024 * 1024, params={"recursive": "1"}))
    if tree.get("truncated"):
        raise SourceError("Cây GitHub quá lớn để liệt kê đầy đủ.")
    base = f"https://raw.githubusercontent.com/{quote(owner, safe='')}/{quote(repo, safe='')}/{ref}/"
    return [(item["path"].rsplit("/", 1)[-1], base + quote(item["path"], safe="/"))
            for item in tree["tree"] if item["type"] == "blob" and item.get("mode") != "120000"
            and item["path"].startswith(prefix) and item["path"].lower().endswith(".gif")]


async def expand_source(session, url: str, drive_key: str):
    parsed = _url(url)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.hostname == "drive.google.com":
        query = parse_qs(parsed.query)
        resource = query.get("resourcekey", [None])[0]
        if len(parts) >= 2 and parts[-2] == "folders":
            return await _drive_folder(session, parts[-1], resource, drive_key)
        if parts[:2] == ["file", "d"] and len(parts) >= 3:
            return [(parts[2], _drive_file(parts[2], resource))]
        if query.get("id"):
            file_id = query["id"][0]
            return [(file_id, _drive_file(file_id, resource))]
    if parsed.hostname == "github.com" and len(parts) >= 2:
        return await _github_folder(session, parts)
    return [(parts[-1] if parts else parsed.hostname, url)]
