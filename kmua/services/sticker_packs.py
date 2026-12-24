"""Convert GIFs and manage bot-created Telegram video sticker packs."""

import asyncio
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp
import aiosqlite

from kmua.config import app_config

DB_PATH = Path("data/sticker_packs.sqlite3")
MAX_VIDEO_BYTES = 256 * 1024


class PackError(ValueError):
    def __init__(self, message: str, *, invalid_sticker: bool = False):
        super().__init__(message)
        self.invalid_sticker = invalid_sticker


async def convert_gif(data: bytes) -> bytes:
    if len(data) < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        raise PackError("Không phải file GIF.")
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    if not 0 < width <= 4096 or not 0 < height <= 4096:
        raise PackError("Kích thước GIF vượt giới hạn (4096px mỗi cạnh).")

    with TemporaryDirectory(prefix="sticker-gif-") as directory:
        source = Path(directory) / "input.gif"
        target = Path(directory) / "output.webm"
        source.write_bytes(data)
        for quality, fps in ((32, 24), (42, 18), (52, 12), (60, 8)):
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-protocol_whitelist", "file", "-max_pixels", "16777216", "-threads", "1",
                "-f", "gif", "-i", str(source), "-t", "3", "-an", "-sn", "-dn",
                "-filter_threads", "1", "-vf", f"scale=512:512:force_original_aspect_ratio=decrease,setsar=1,fps={fps}",
                "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-auto-alt-ref", "0",
                "-deadline", "good", "-cpu-used", "4", "-threads", "2", "-crf", str(quality),
                "-b:v", "0", str(target), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(12):
                    code = await proc.wait()
            except (TimeoutError, asyncio.CancelledError):
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                raise
            if code != 0:
                raise PackError("FFmpeg không đọc được GIF.")
            if 0 < target.stat().st_size <= MAX_VIDEO_BYTES:
                return target.read_bytes()
    raise PackError("Không thể nén sticker xuống 256 KiB.")


class TelegramPacks:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def call(self, method, params):
        url = f"https://api.telegram.org/bot{app_config.token}/{method}"
        try:
            async with self.session.post(url, json=params, allow_redirects=False) as response:
                data = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise PackError("Không liên lạc được với Telegram.") from None
        if not data.get("ok"):
            description = str(data.get("description", "")).upper()
            raise PackError(
                f"Telegram từ chối {method} ({data.get('error_code', 'unknown')}).",
                invalid_sticker=any(code in description for code in (
                    "STICKER_VIDEO_", "STICKER_FILE_INVALID", "STICKER_PNG_",
                    "STICKER_TGS_", "STICKER_MEDIA_", "MEDIA_INVALID", "WEBM_",
                )),
            )
        return data["result"]

    async def upload(self, user_id: int, video: bytes, emoji: str):
        form = aiohttp.FormData()
        form.add_field("user_id", str(user_id))
        form.add_field("sticker_format", "video")
        form.add_field("sticker", video, filename="sticker.webm", content_type="video/webm")
        url = f"https://api.telegram.org/bot{app_config.token}/uploadStickerFile"
        try:
            async with self.session.post(url, data=form, allow_redirects=False) as response:
                data = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise PackError("Không tải được sticker lên Telegram.") from None
        if not data.get("ok"):
            raise PackError(f"Telegram từ chối file sticker ({data.get('error_code', 'unknown')}).")
        return {"sticker": data["result"]["file_id"], "format": "video", "emoji_list": [emoji]}


def new_pack_name(username: str) -> str:
    return f"gif_{secrets.token_hex(6)}_by_{username}"


async def packs(user_id: int, *, save: str | None = None) -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS sticker_packs (name TEXT PRIMARY KEY, owner INTEGER NOT NULL)")
        if save is not None:
            await db.execute("INSERT INTO sticker_packs(name, owner) VALUES (?, ?)", (save, user_id))
        await db.commit()
        async with db.execute("SELECT name FROM sticker_packs WHERE owner = ? ORDER BY rowid DESC", (user_id,)) as rows:
            return [row[0] for row in await rows.fetchall()]
