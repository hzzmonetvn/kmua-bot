import asyncio
import mimetypes
import tarfile
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo
from io import BytesIO
from typing import Any

import pyrogram
from pydantic_ai import (
    AudioUrl,
    BinaryContent,
    DocumentUrl,
    ImageUrl,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
    VideoUrl,
)
from pydantic_ai.messages import (
    MULTI_MODAL_CONTENT_TYPES,
    ModelMessage,
    ModelRequest,
)
from pyrogram.client import Client as PyrogramClient

from waku import affection, common
from waku.common.memory_store import memttlcache
from waku.common.utils import is_explicit_reply
from waku.config import app_config
from waku.logger import logger
from waku.plugins.agent import datatype, state
from waku.plugins.agent.message_text import get_message_text_markdown


def _bdecode(b: bytes, idx: int = 0) -> tuple[Any, int]:
    """Decode bencoded data (used for .torrent files)."""
    if idx >= len(b):
        raise ValueError("Unexpected end of bencoded data")
    c = b[idx : idx + 1]
    if c == b"i":
        end = b.index(b"e", idx + 1)
        return int(b[idx + 1 : end]), end + 1
    elif c.isdigit():
        colon = b.index(b":", idx)
        length = int(b[idx:colon])
        start = colon + 1
        return b[start : start + length], start + length
    elif c == b"l":
        idx += 1
        res = []
        while idx < len(b) and b[idx : idx + 1] != b"e":
            val, idx = _bdecode(b, idx)
            res.append(val)
        return res, idx + 1
    elif c == b"d":
        idx += 1
        res = {}
        while idx < len(b) and b[idx : idx + 1] != b"e":
            k, idx = _bdecode(b, idx)
            v, idx = _bdecode(b, idx)
            key_str = k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
            res[key_str] = v
        return res, idx + 1
    raise ValueError(f"Invalid bencode prefix: {c!r}")


def _parse_torrent_info(raw_bytes: bytes, file_name: str) -> str:
    """Extract metadata and file list from a .torrent file."""
    try:
        data, _ = _bdecode(raw_bytes)
        if not isinstance(data, dict):
            return f"[Torrent: {file_name or 'file.torrent'}]"
        info = data.get("info", {})
        if not isinstance(info, dict):
            return f"[Torrent: {file_name or 'file.torrent'}]"

        name = info.get("name")
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        elif not name:
            name = file_name or "torrent"

        lines = [f"[Torrent File: {file_name or name}]"]
        if "comment" in data:
            c = data["comment"]
            if isinstance(c, bytes):
                c = c.decode("utf-8", "replace")
            lines.append(f"Comment: {c}")
        if "created by" in data:
            cb = data["created by"]
            if isinstance(cb, bytes):
                cb = cb.decode("utf-8", "replace")
            lines.append(f"Created by: {cb}")

        # Check files
        if "files" in info and isinstance(info["files"], list):
            files = info["files"]
            total_size = sum(f.get("length", 0) for f in files if isinstance(f, dict))
            total_mb = total_size / (1024 * 1024)
            lines.append(f"Total files: {len(files)} (Total size: {total_mb:.2f} MB)")
            for f in files[:50]:
                if not isinstance(f, dict):
                    continue
                path_parts = f.get("path", [])
                p_str = "/".join(
                    p.decode("utf-8", "replace") if isinstance(p, bytes) else str(p)
                    for p in path_parts
                )
                length_kb = f.get("length", 0) / 1024
                lines.append(f"- {p_str} ({length_kb:.1f} KB)")
            if len(files) > 50:
                lines.append(f"... and {len(files) - 50} more files")
        elif "length" in info:
            length_mb = info["length"] / (1024 * 1024)
            lines.append(f"Single file: {name} ({length_mb:.2f} MB)")
        return "\n".join(lines)
    except Exception as e:
        return f"[Torrent File: {file_name or 'file.torrent'} - parse error: {e}]"


async def _download_media_with_timeout(
    client: PyrogramClient,
    file_id: str,
    timeout: int | None = None,
) -> BytesIO | None:
    """Download media with optional timeout to prevent long blocking.

    Args:
        client: Pyrogram client
        file_id: File ID to download
        timeout: Timeout in seconds (None means use config default, 0 means no timeout)

    Returns:
        BytesIO object or None if download failed/timed out
    """
    timeout_val = timeout if timeout is not None else app_config.agent_download_timeout

    try:
        if timeout_val > 0:
            result = await asyncio.wait_for(
                client.download_media(message=file_id, in_memory=True),
                timeout=timeout_val,
            )
        else:
            result = await client.download_media(message=file_id, in_memory=True)

        if isinstance(result, BytesIO):
            return result
        return None
    except TimeoutError:
        logger.warning(
            f"Download timed out after {timeout_val}s for file_id: {file_id[:20]}..."
        )
        return None
    except Exception as e:
        logger.debug(f"Download failed: {e.__class__.__name__}: {e}")
        return None


def get_agent_affection_prompt(rank: float) -> str | None:
    prompts = app_config.agent_affection_prompts
    sorted_ranks = sorted(prompts.keys(), reverse=True)
    for r in sorted_ranks:
        if rank >= float(r):
            return prompts[r]
    return None


async def get_input_prompt(
    client: PyrogramClient,
    message: pyrogram.types.Message,
    include_nearby: int = 0,
    ctx: datatype.ContextInfo | Any | None = None,
) -> tuple[list[UserContent], bool]:
    """Build the user prompt list and return whether the current message itself
    contains media that requires multimodal understanding.

    The second element is True only when the *current* message (or its direct
    reply_to_message) contributed a BinaryContent item — nearby group context
    messages and deep reply-chain entries are intentionally excluded so that the
    smart text model is not swapped out just because unrelated media exists nearby.
    """

    # 公共的单条消息提取逻辑：只获取当前消息本身的媒体，不获取回复消息的媒体
    def get_media_and_message(
        m: pyrogram.types.Message,
    ) -> tuple[pyrogram.enums.MessageMediaType | None, pyrogram.types.Message | None]:
        if m.media:
            return m.media, m
        return None, None

    async def build_contents_from_message(
        msg: pyrogram.types.Message,
        ctx_text: str | None = None,
        include_media: bool = True,
    ) -> list[UserContent]:
        contents: list[UserContent] = []
        formatted_text = get_message_text_markdown(msg)
        text_part = f"{ctx_text or ''}\n{formatted_text}".strip()
        if text_part:
            contents.append(text_part)

        media, media_message = get_media_and_message(msg)

        # Poll: pure-text representation, no multimodal config required
        if (
            media == pyrogram.enums.MessageMediaType.POLL
            and media_message
            and media_message.poll
        ):
            poll = media_message.poll
            poll_type = "quiz" if poll.type == pyrogram.enums.PollType.QUIZ else "poll"
            poll_status = "closed" if poll.is_closed else "active"
            lines = [
                f"[{poll_type}|{poll_status}"
                f"|voters:{poll.total_voter_count}"
                f"{'|multiple_choice' if poll.allows_multiple_answers else ''}"
                f"{'|anonymous' if poll.is_anonymous else ''}]",
                f"Q: {poll.question}",
            ]
            for i, opt in enumerate(poll.options or []):
                marker = ""
                if poll.correct_option_ids is not None and i in poll.correct_option_ids:
                    marker = " ✓"
                lines.append(f"  {i + 1}. {opt.text} ({opt.voter_count} votes){marker}")
            if poll.explanation:
                lines.append(f"Explanation: {poll.explanation}")
            contents.append("\n".join(lines))

        if media and media_message and app_config.agent_multimodal and include_media:
            match media:
                case pyrogram.enums.MessageMediaType.PHOTO:
                    photo = media_message.photo
                    if (
                        "photo" in app_config.agent_multimodal_inputs
                        and photo
                        and photo.file_id
                    ):
                        photo_file = await _download_media_with_timeout(
                            client, photo.file_id
                        )
                        if photo_file:
                            contents.append(
                                BinaryContent(
                                    data=photo_file.getvalue(),
                                    media_type="image/jpeg",
                                )
                            )
                case pyrogram.enums.MessageMediaType.VIDEO:
                    video = media_message.video
                    if (
                        video
                        and video.file_id
                        and video.mime_type
                        and video.file_size
                        and video.file_size <= 20 * 1024 * 1024
                    ):
                        if "video" in app_config.agent_multimodal_inputs:
                            video_file = await _download_media_with_timeout(
                                client, video.file_id
                            )
                            if video_file:
                                contents.append(
                                    BinaryContent(
                                        data=video_file.getvalue(),
                                        media_type=video.mime_type,
                                    )
                                )
                case pyrogram.enums.MessageMediaType.ANIMATION:
                    animation = media_message.animation
                    if (
                        animation
                        and animation.file_id
                        and animation.file_size
                        and animation.file_size <= 20 * 1024 * 1024
                    ):
                        if (
                            "animation" in app_config.agent_multimodal_inputs
                            or "video" in app_config.agent_multimodal_inputs
                        ):
                            anim_file = await _download_media_with_timeout(
                                client, animation.file_id
                            )
                            if anim_file:
                                contents.append(
                                    BinaryContent(
                                        data=anim_file.getvalue(),
                                        media_type=animation.mime_type or "video/mp4",
                                    )
                                )
                case pyrogram.enums.MessageMediaType.AUDIO:
                    audio = media_message.audio
                    if (
                        audio
                        and audio.file_id
                        and audio.mime_type
                        and audio.file_size
                        and audio.file_size <= 10 * 1024 * 1024
                    ):
                        if "audio" in app_config.agent_multimodal_inputs:
                            audio_file = await _download_media_with_timeout(
                                client, audio.file_id
                            )
                            if audio_file:
                                contents.append(
                                    BinaryContent(
                                        data=audio_file.getvalue(),
                                        media_type=audio.mime_type,
                                    )
                                )
                case pyrogram.enums.MessageMediaType.VOICE:
                    voice = media_message.voice
                    if (
                        voice
                        and voice.file_id
                        and voice.mime_type
                        and voice.file_size
                        and voice.file_size <= 10 * 1024 * 1024
                    ):
                        if "audio" in app_config.agent_multimodal_inputs:
                            voice_file = await _download_media_with_timeout(
                                client, voice.file_id
                            )
                            if voice_file:
                                contents.append(
                                    BinaryContent(
                                        data=voice_file.getvalue(),
                                        media_type=voice.mime_type,
                                    )
                                )
                case pyrogram.enums.MessageMediaType.DOCUMENT:
                    document = media_message.document
                    if (
                        document
                        and document.file_id
                        and document.file_size <= 10 * 1024 * 1024
                    ):
                        mime_type = document.mime_type
                        file_name = document.file_name or ""
                        # .txt tg 返回的是 'text/plain; charset=utf-8'
                        # markdown 返回的却是 'text/markdown'...
                        if not mime_type:
                            thetype, _ = mimetypes.guess_type(file_name)
                            mime_type = thetype or "application/octet-stream"

                        clean_mime = mime_type.split(";")[0].strip().lower()

                        # Image sent as document (e.g. uncompressed photo, PNG, WEBP, JPEG)
                        is_image_doc = (
                            clean_mime.startswith("image/")
                            or file_name.lower().endswith(
                                (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")
                            )
                        )
                        if is_image_doc and "photo" in app_config.agent_multimodal_inputs:
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                contents.append(
                                    BinaryContent(
                                        data=doc_file.getvalue(),
                                        media_type=clean_mime
                                        if clean_mime.startswith("image/")
                                        else "image/jpeg",
                                    )
                                )
                        elif clean_mime.startswith("text/") or file_name.lower().endswith(
                            (
                                ".txt",
                                ".md",
                                ".py",
                                ".json",
                                ".yaml",
                                ".yml",
                                ".toml",
                                ".csv",
                                ".tsv",
                                ".log",
                                ".sh",
                                ".bash",
                                ".zsh",
                                ".js",
                                ".ts",
                                ".jsx",
                                ".tsx",
                                ".html",
                                ".css",
                                ".xml",
                                ".sql",
                                ".c",
                                ".cpp",
                                ".h",
                                ".hpp",
                                ".rs",
                                ".go",
                                ".java",
                                ".kt",
                                ".php",
                                ".rb",
                                ".lua",
                                ".env",
                                ".ini",
                                ".conf",
                            )
                        ):
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                raw_bytes = doc_file.getvalue()
                                decoded_text = None
                                for encoding in ("utf-8", "gb18030", "latin-1"):
                                    try:
                                        decoded_text = raw_bytes.decode(encoding)
                                        break
                                    except UnicodeDecodeError:
                                        continue
                                if decoded_text is not None:
                                    header = f"[{file_name}]\n" if file_name else ""
                                    contents.append(f"{header}{decoded_text}")
                        elif (
                            clean_mime == "application/zip"
                            or clean_mime == "application/x-zip-compressed"
                            or file_name.lower().endswith(".zip")
                        ):
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                try:
                                    with zipfile.ZipFile(doc_file) as zf:
                                        infolist = zf.infolist()
                                        lines = [f"[Archive ZIP: {file_name or 'archive.zip'}]"]
                                        lines.append(f"Total files: {len(infolist)}")
                                        # List up to 50 items
                                        for info in infolist[:50]:
                                            size_kb = info.file_size / 1024
                                            lines.append(f"- {info.filename} ({size_kb:.1f} KB)")
                                        if len(infolist) > 50:
                                            lines.append(f"... and {len(infolist) - 50} more files")
                                        contents.append("\n".join(lines))
                                except Exception as ze:
                                    contents.append(f"[Archive ZIP: {file_name or 'archive.zip'} - unreadable: {ze}]")
                        elif (
                            clean_mime in ("application/x-tar", "application/gzip", "application/x-gzip", "application/x-compressed-tar")
                            or file_name.lower().endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2"))
                        ):
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                try:
                                    with tarfile.open(fileobj=doc_file) as tf:
                                        members = tf.getmembers()
                                        lines = [f"[Archive TAR: {file_name or 'archive.tar'}]"]
                                        lines.append(f"Total files: {len(members)}")
                                        for m in members[:50]:
                                            size_kb = m.size / 1024
                                            lines.append(f"- {m.name} ({size_kb:.1f} KB)")
                                        if len(members) > 50:
                                            lines.append(f"... and {len(members) - 50} more files")
                                        contents.append("\n".join(lines))
                                except Exception as te:
                                    contents.append(f"[Archive TAR: {file_name or 'archive.tar'} - unreadable: {te}]")
                        elif (
                            clean_mime in ("application/x-bittorrent", "application/x-torrent")
                            or file_name.lower().endswith(".torrent")
                        ):
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                contents.append(
                                    _parse_torrent_info(doc_file.getvalue(), file_name)
                                )
                        elif (
                            clean_mime in app_config.agent_multimodal_inputs
                            or "document" in app_config.agent_multimodal_inputs
                            or clean_mime.startswith(("image/", "video/", "audio/"))
                        ):
                            doc_file = await _download_media_with_timeout(
                                client, document.file_id
                            )
                            if doc_file:
                                supported_binary_prefixes = ("image/", "video/", "audio/")
                                supported_binary_exact = (
                                    "application/pdf",
                                    "application/json",
                                    "application/xml",
                                    "application/yaml",
                                    "application/x-yaml",
                                )
                                if (
                                    clean_mime.startswith(supported_binary_prefixes)
                                    or clean_mime in supported_binary_exact
                                ):
                                    contents.append(
                                        BinaryContent(
                                            data=doc_file.getvalue(),
                                            media_type=clean_mime,
                                        )
                                    )
                                else:
                                    # Fallback for unsupported binary formats (rar, tar, bin, exe, etc.)
                                    size_kb = len(doc_file.getvalue()) / 1024
                                    contents.append(
                                        f"[File: {file_name or 'file'} | Type: {clean_mime} | Size: {size_kb:.1f} KB]"
                                    )
                case pyrogram.enums.MessageMediaType.STICKER:
                    sticker = media_message.sticker
                    if (
                        sticker
                        and sticker.file_id
                        and "photo" in app_config.agent_multimodal_inputs
                    ):
                        if sticker.is_animated:
                            pass
                        elif sticker.is_video:
                            sticker_file = await _download_media_with_timeout(
                                client, sticker.file_id
                            )
                            if sticker_file:
                                frame = await common.webm_first_frame(
                                    sticker_file.getvalue()
                                )
                                if frame:
                                    contents.append(
                                        BinaryContent(
                                            data=frame,
                                            media_type="image/webp",
                                        )
                                    )
                        else:
                            sticker_file = await _download_media_with_timeout(
                                client, sticker.file_id
                            )
                            if sticker_file:
                                contents.append(
                                    BinaryContent(
                                        data=sticker_file.getvalue(),
                                        media_type="image/webp",
                                    )
                                )
        return contents

    user_prompt: list[UserContent] = []
    seen_msg_ids: set[int] = set()

    # 处理回复消息链：从当前消息向上追溯
    # 注意：在话题群组中，需要检查是否是真正的用户回复
    reply_chain: list[pyrogram.types.Message] = []
    current = message
    while len(reply_chain) < 10:
        # 检查是否是明确的用户回复（非话题自动回复）
        if not is_explicit_reply(current):
            break
        if not current.reply_to_message:
            break
        reply_chain.append(current.reply_to_message)
        current = current.reply_to_message
    reply_chain.reverse()

    # 检测回复链是否是 bot 与用户交替对话的历史记录（已存在于 message history 中）。
    # 判定规则：链上奇数位置（bot 发送，回复用户）和偶数位置（用户发送，回复 bot）
    # 交替出现，遍历完整链（短链）或连续满足条件达到深度 6（长链）即判定成立。
    # 判定成立时截断为只保留最后一条（用户直接回复的那条 bot 消息），避免与
    # message history 重复。
    _HISTORY_CHAIN_CHECK_DEPTH = 6
    bot_id = client.me.id if client.me else None
    if bot_id is not None and len(reply_chain) >= 2:
        # reply_chain 已是从旧到新排列。
        # 从新到旧遍历更直观：reply_chain[-1] 是用户直接回复的消息（应为 bot 发的），
        # reply_chain[-2] 是再上一条（应为用户发的），以此类推。
        is_history_chain = True
        check_depth = 0
        # 从链尾（最新）往前，成对检查 [bot消息, 用户消息]
        for i in range(len(reply_chain) - 1, 0, -2):
            bot_msg = reply_chain[i]  # 较新，应为 bot 发送
            user_msg = reply_chain[i - 1]  # 较旧，应为用户发送
            bot_msg_is_bot = (
                bot_msg.from_user is not None and bot_msg.from_user.id == bot_id
            )
            user_msg_is_user = (
                user_msg.from_user is None or user_msg.from_user.id != bot_id
            )
            if not bot_msg_is_bot or not user_msg_is_user:
                is_history_chain = False
                break
            check_depth += 1
            if check_depth >= _HISTORY_CHAIN_CHECK_DEPTH:
                break  # 连续满足 6 层，视为判定成立
        if is_history_chain:
            # 只保留最后一条（用户直接回复的 bot 消息）
            reply_chain = reply_chain[-1:]

    has_reply = bool(reply_chain)

    # include_nearby > 0 时，先追加前面 N 条消息（从旧到新）
    if include_nearby and include_nearby > 0 and message.chat and message.chat.id:
        message_ids = []
        base_id = message.id
        for i in range(include_nearby):
            mid = base_id - i - 1
            if mid > 0:
                message_ids.append(mid)
        message_ids.reverse()

        if message_ids:
            prev_msgs = await common.get_cached_messages_objects(
                message.chat.id, message_ids
            )
            closest_media_msg: pyrogram.types.Message | None = None
            for prev_msg in reversed(prev_msgs):
                if prev_msg.media and not closest_media_msg:
                    closest_media_msg = prev_msg
                    break
            for prev_msg in prev_msgs:
                if prev_msg.id in seen_msg_ids:
                    continue
                seen_msg_ids.add(prev_msg.id)
                sender_name = "未知用户"
                sender_id_part = ""
                if prev_msg.from_user:
                    sender_name = prev_msg.from_user.first_name or "未知用户"
                    sender_id_part = f"|发送者ID:{prev_msg.from_user.id}"
                elif prev_msg.sender_chat:
                    sender_name = prev_msg.sender_chat.title or "未知频道"
                    sender_id_part = f"|发送者ID:{prev_msg.sender_chat.id}"
                include_media = (
                    not has_reply
                    and closest_media_msg is not None
                    and prev_msg.id == closest_media_msg.id
                )
                user_prompt.extend(
                    await build_contents_from_message(
                        prev_msg,
                        f"[群聊消息|发送者:{sender_name}{sender_id_part}|消息ID:{prev_msg.id}]",
                        include_media=include_media,
                    )
                )

    # 处理回复消息链，只在最后一条（当前消息直接回复的）中包含媒体
    if reply_chain:
        last_idx = len(reply_chain) - 1
        for idx, reply_msg in enumerate(reply_chain):
            if reply_msg.id in seen_msg_ids:
                continue
            seen_msg_ids.add(reply_msg.id)
            sender_name = "未知用户"
            sender_id_part = ""
            if reply_msg.from_user:
                sender_name = reply_msg.from_user.first_name or "未知用户"
                sender_id_part = f"|发送者ID:{reply_msg.from_user.id}"
            elif reply_msg.sender_chat:
                sender_name = reply_msg.sender_chat.title or "未知频道"
                sender_id_part = f"|发送者ID:{reply_msg.sender_chat.id}"
            user_prompt.extend(
                await build_contents_from_message(
                    reply_msg,
                    f"[被引用的消息|发送者:{sender_name}{sender_id_part}|消息ID:{reply_msg.id}]",
                    include_media=(idx == last_idx),
                )
            )

    # 最后追加当前消息（带 ctx），并检测是否含有需要多模态理解的媒体
    sender = message.sender_chat or message.from_user
    sender_name: str = (
        (
            getattr(sender, "first_name", None)
            or getattr(sender, "title", None)
            or "未知用户"
        )
        if sender
        else "未知用户"
    )
    sender_id_str = f"|发送者ID:{sender.id}" if sender and getattr(sender, "id", None) else ""
    current_msg_label = f"[当前消息|发送者:{sender_name}{sender_id_str}|消息ID:{message.id}]"
    if ctx is None:
        ctx_str = ""
    elif isinstance(ctx, datatype.ContextInfo):
        ctx_str = ctx.to_text()
    elif isinstance(ctx, dict):
        ctx_str = "\n".join(f"{k}: {v}" for k, v in ctx.items() if v is not None)
    else:
        ctx_str = str(ctx)
    ctx_text = f"{current_msg_label}\n{ctx_str}" if ctx_str else current_msg_label
    user_prompt.extend(
        await build_contents_from_message(
            message, ctx_text=ctx_text, include_media=True
        )
    )
    needs_multimodal = any(
        isinstance(item, (ImageUrl, AudioUrl, DocumentUrl, VideoUrl, BinaryContent))
        for item in user_prompt
    )

    return user_prompt, needs_multimodal


async def build_ctx_info(
    message: pyrogram.types.Message,
    user: pyrogram.types.User | pyrogram.types.Chat,
    user_data: Any,
    history: list[ModelMessage],
    is_group_chat: bool,
) -> datatype.ContextInfo | None:
    """Build ContextInfo for the current message.

    Returns None if history is non-empty (ctx_info is only sent at the start
    of a conversation).
    """
    if len(history) != 0:
        return None

    ctx_info = datatype.ContextInfo(
        user_data=datatype.UserData(
            user_id=user.id,
            full_name=user_data.full_name,
            username=user_data.username,
            config={"lang": user_data.user_config.lang}
            if user_data.user_config
            else None,
        ),
        chat_type=message.chat.type.name
        if message.chat and message.chat.type
        else None,
        msg_id=message.id,
        current_time=datetime.now(ZoneInfo(app_config.timezone)).isoformat(),
        is_group_chat=is_group_chat,
    )
    if is_explicit_reply(message) and message.reply_to_message:
        reply_to = message.reply_to_message
        ctx_info.reply_to_msg_id = reply_to.id
        ctx_info.reply_to_msg_text = reply_to.text or reply_to.caption
        reply_sender = reply_to.sender_chat or reply_to.from_user
        if reply_sender and reply_sender.id:
            ctx_info.reply_to_user_id = reply_sender.id
            ctx_info.reply_to_user_name = (
                getattr(reply_sender, "first_name", None)
                or getattr(reply_sender, "title", None)
            )
            ctx_info.reply_to_username = getattr(reply_sender, "username", None)
    memory = await memttlcache.get(state.memory_key(user.id))
    if memory and isinstance(memory, datatype.ChatMemoryy):
        ctx_info.memory_about_user = memory
    affection_rank = await affection.get_affection_rank(user_data.id)
    append_prompt = get_agent_affection_prompt(affection_rank)
    if append_prompt:
        ctx_info.append_prompt = append_prompt
    if message.guest_query_id:
        ctx_info.append_prompt = (
            (ctx_info.append_prompt or "")
            + "\n[Guest Mode] You are operating in guest mode. "
            "You can only send a single text reply. "
            "You cannot access chat history, send media, stickers, reactions, or polls."
        )
    return ctx_info


def check_needs_multimodal(
    user_prompt: list[UserContent],
    history: list[ModelMessage],
) -> bool:
    """Return True if the user_prompt or any message in history contains
    multimodal content (image, audio, video, document, binary)."""
    if any(isinstance(item, MULTI_MODAL_CONTENT_TYPES) for item in user_prompt):
        return True
    for msg in history:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart):
                content = part.content
                if isinstance(content, list) and any(
                    isinstance(item, MULTI_MODAL_CONTENT_TYPES) for item in content
                ):
                    return True
            elif isinstance(part, ToolReturnPart):
                if part.has_content and isinstance(
                    part.content, MULTI_MODAL_CONTENT_TYPES
                ):
                    return True
    return False
