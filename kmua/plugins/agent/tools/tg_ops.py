"""A single tool that calls Telegram methods, using Telegram Bot API naming.

The API mirrors the Telegram Bot API: `method` is a Bot API method name and
`params` uses the Bot API field names. Only a whitelist of sending/expressive
methods is exposed, plus kmua-specific extensions. chat_id defaults to the
current chat; the only other allowed target is the current user.
"""

from __future__ import annotations

from contextvars import ContextVar
from io import BytesIO
from typing import Any

import pyrogram
import pyrogram.errors
from pydantic_ai import RunContext

from kmua.common.safe_http import UnsafeUrlError, safe_download_bytes
from kmua.common.upload import UPLOAD_THRESHOLD_BYTES, UploadError, upload_file
from kmua.logger import logger

from .. import datatype, turn_tokens
from . import block, code_repo, io, send_ops, workspace

# method -> (pyrogram client method, allowed params, required params)
_METHODS: dict[str, tuple[str, set[str], set[str]]] = {
    "sendMessage": (
        "send_message",
        {"text", "parse_mode", "disable_web_page_preview", "reply_to_message_id",
            "reply_markup",
        },
        {"text"},
    ),
    "sendPhoto": (
        "send_photo",
        {"photo", "caption", "has_spoiler", "reply_to_message_id",
            "reply_markup",
        },
        {"photo"},
    ),
    "sendDocument": (
        "send_document",
        {"document", "content", "file_name", "caption", "reply_to_message_id",
            "reply_markup",
        },
        set(),
    ),
    "sendReaction": (
        "send_reaction",
        {"message_id", "emoji"},
        {"emoji"},
    ),
    "sendPoll": (
        "send_poll",
        {
            "question",
            "options",
            "is_anonymous",
            "allows_multiple_answers",
            "reply_to_message_id",
            "reply_markup",
        },
        {"question", "options"},
    ),
    "sendDice": ("send_dice", {"emoji"}, set()),
    # --- keyboards and edit/delete -------------------------------------
    "editMessageText": (
        "edit_message_text",
        {"message_id", "text", "parse_mode", "disable_web_page_preview", "reply_markup"},
        {"message_id", "text"},
    ),
    "editMessageReplyMarkup": (
        "edit_message_reply_markup",
        {"message_id", "reply_markup"},
        {"message_id"},
    ),
    "editMessageCaption": (
        "edit_message_caption",
        {"message_id", "caption", "parse_mode", "reply_markup"},
        {"message_id"},
    ),
    "deleteMessage": ("delete_messages", {"message_id"}, {"message_id"}),
    "copyMessage": (
        "copy_message",
        {"from_chat_id", "message_id", "caption", "reply_markup"},
        {"from_chat_id", "message_id"},
    ),
    "forwardMessage": (
        "forward_messages",
        {"from_chat_id", "message_id"},
        {"from_chat_id", "message_id"},
    ),
    "pinChatMessage": ("pin_chat_message", {"message_id"}, {"message_id"}),
    "unpinChatMessage": ("unpin_chat_message", {"message_id"}, set()),
    # --- locations and contacts ----------------------------------------
    "sendLocation": (
        "send_location",
        {"latitude", "longitude", "reply_to_message_id",
            "reply_markup",
        },
        {"latitude", "longitude"},
    ),
    "sendVenue": (
        "send_venue",
        {
            "latitude",
            "longitude",
            "title",
            "address",
            "foursquare_id",
            "reply_to_message_id",
            "reply_markup",
        },
        {"latitude", "longitude", "title", "address"},
    ),
    "sendContact": (
        "send_contact",
        {"phone_number", "first_name", "last_name", "vcard", "reply_to_message_id",
            "reply_markup",
        },
        {"phone_number", "first_name"},
    ),
    # --- albums, files, chat actions -----------------------------------
    "sendMediaGroup": (
        "send_media_group",
        {"media", "reply_to_message_id",
            "reply_markup",
        },
        {"media"},
    ),
    "sendChatAction": (
        "send_chat_action",
        {"action"},
        {"action"},
    ),
    "sendVideoNote": (
        "send_video_note",
        {"video_note", "length", "reply_to_message_id",
            "reply_markup",
        },
        {"video_note"},
    ),
    # --- games (callback buttons that launch a game) -------------------
    "sendGame": (
        "send_game",
        {"game_short_name", "reply_markup", "reply_to_message_id"},
        {"game_short_name"},
    ),
    "setGameScore": (
        "set_game_score",
        {"user_id", "score", "force", "disable_edit_message", "message_id"},
        {"user_id", "score"},
    ),
    "sendAudio": (
        "send_audio",
        {"audio", "caption", "reply_to_message_id",
            "reply_markup",
        },
        {"audio"},
    ),
    "sendVideo": (
        "send_video",
        {"video", "caption", "reply_to_message_id",
            "reply_markup",
        },
        {"video"},
    ),
    "sendVoice": (
        "send_voice",
        {"voice", "caption", "reply_to_message_id",
            "reply_markup",
        },
        {"voice"},
    ),
    "sendAnimation": (
        "send_animation",
        {"animation", "caption", "reply_to_message_id",
            "reply_markup",
        },
        {"animation"},
    ),
}

_MEDIA_FIELDS = {
    "photo",
    "document",
    "audio",
    "video",
    "voice",
    "animation",
    "video_note",
}

# Media fetched from a URL can be a full video or archive; the browsing cap of
# 20 MB is too small for that. Above Telegram's upload limit the payload goes to
# a public host instead of being sent, which _media_kwargs decides.
_MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024


def _session_key(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Workspace session key: chat id for groups, user id for private chats."""
    deps = ctx.deps
    return str(deps.user_id) if deps.is_private else str(deps.chat_id)


_KMUA_EXTENSIONS = {
    "scheduleMessage",
    "blockUser",
}


def _method_list() -> str:
    standard = ", ".join(sorted(_METHODS))
    ext = ", ".join(sorted(_KMUA_EXTENSIONS))
    return f"{standard}, {ext}"


async def _call_kmua_extension(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any],
    chat_id: int,
) -> str:
    if method == "scheduleMessage":
        text = params.get("text")
        schedule_time = params.get("schedule_time")
        if not text or not schedule_time:
            return "Error: scheduleMessage requires text and schedule_time."
        return await send_ops.schedule_message(
            ctx, str(schedule_time), text=str(text), chat_id=chat_id
        )
    if method == "blockUser":
        try:
            duration = int(params.get("duration_minutes") or 0)
        except (TypeError, ValueError):
            return "Error: blockUser requires duration_minutes (integer)."
        if duration <= 0:
            return "Error: blockUser requires duration_minutes (1-10080)."
        return await block.block_user(
            ctx,
            duration,
            ctx.deps.user_id,
            str(params.get("reason") or ""),
        )
    return f"Error: Unknown method: {method}"


def _as_message_id(value: Any) -> int | None:
    """value as a Telegram message id, or None when it cannot be one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _as_chat_id(value: Any) -> int | None:
    """value as a Telegram chat id, including negative ids."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        token = value.strip()
        if token.lstrip("-").isdigit():
            return int(token)
    return None


def _resolve_chat_id(
    ctx: RunContext[datatype.ContextDeps], params: dict[str, Any]
) -> tuple[int | None, str | None]:
    """Pop ``chat_id`` and restrict it to the current chat or current user."""
    raw = params.pop("chat_id", None)
    if raw is None:
        return ctx.deps.chat_id, None
    target = _as_chat_id(raw)
    if target is None or target not in (ctx.deps.chat_id, ctx.deps.user_id):
        return None, (
            f"Error: chat_id must be the current chat ({ctx.deps.chat_id}) "
            f"or current user ({ctx.deps.user_id})."
        )
    return target, None


async def _convert_params(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Map Bot API params to pyrogram kwargs. Returns (kwargs, error)."""
    chat = getattr(ctx.deps.message, "chat", None) if ctx.deps.message else None
    chat_type = getattr(chat, "type", None) if chat is not None else None
    _markup_allows_webapp.set(
        chat_type is pyrogram.enums.ChatType.PRIVATE
        or getattr(chat_type, "value", chat_type) == "private"
        or str(chat_type).rsplit(".", 1)[-1].lower() == "private"
    )
    _, allowed, required = _METHODS[method]
    unknown = set(params) - allowed
    if unknown:
        return None, (
            f"Error: Unknown field(s) for {method}: {', '.join(sorted(unknown))}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )
    if method == "sendDocument" and "content" in params and "document" in params:
        return None, "Error: sendDocument takes either document or content, not both."
    if (
        method == "sendDocument"
        and "content" not in params
        and "document" not in params
    ):
        return None, "Error: sendDocument requires document or content."
    missing = required - set(params)
    if missing:
        return (
            None,
            f"Error: Missing required field(s) for {method}: {', '.join(sorted(missing))}.",
        )
    kwargs: dict[str, Any] = {}
    for key, value in params.items():
        if key == "parse_mode":
            if value is None:
                kwargs[key] = None
            elif isinstance(value, str):
                normalized = value.strip().lower()
                mapping = {
                    "html": pyrogram.enums.ParseMode.HTML,
                    "markdown": pyrogram.enums.ParseMode.MARKDOWN,
                    "markdownv2": pyrogram.enums.ParseMode.MARKDOWN,
                    "markdown2": pyrogram.enums.ParseMode.MARKDOWN,
                    "md": pyrogram.enums.ParseMode.MARKDOWN,
                    "default": pyrogram.enums.ParseMode.DEFAULT,
                    "disabled": pyrogram.enums.ParseMode.DISABLED,
                    "none": None,
                }
                if normalized in mapping:
                    kwargs[key] = mapping[normalized]
                else:
                    return None, (
                        f"Error: Invalid parse_mode '{value}'. "
                        "Allowed: HTML, Markdown, MarkdownV2, disabled, default."
                    )
            elif isinstance(value, pyrogram.enums.ParseMode):
                kwargs[key] = value
            else:
                return None, (
                    f"Error: Invalid parse_mode '{value}'. "
                    "Allowed: HTML, Markdown, MarkdownV2, disabled, default."
                )
            continue
        if key == "reply_to_message_id":
            kwargs["reply_parameters"] = pyrogram.types.ReplyParameters(
                message_id=int(value)
            )
        elif key == "reply_markup":
            markup, error = _build_markup(value)
            if error:
                return None, error
            kwargs["reply_markup"] = markup
        elif method == "sendReaction" and key == "message_id":
            if value is None:
                # JSON null means "not given": fall through to the default below.
                continue
            target = _as_message_id(value)
            if target is None:
                return None, (
                    f"Error: Invalid message_id for sendReaction: {value!r}. "
                    "Use a positive Telegram message id, or omit message_id to "
                    "react to the message being answered."
                )
            kwargs[key] = target
        elif key == "disable_web_page_preview":
            kwargs["link_preview_options"] = pyrogram.types.LinkPreviewOptions(
                is_disabled=bool(value)
            )
        elif key == "options":
            kwargs["options"] = list(value)
        elif method == "sendDocument" and key == "content":
            extra, note = await _media_kwargs(
                method,
                "document",
                str(params.get("file_name") or "document.txt"),
                str(value).encode("utf-8"),
            )
            if note:
                return None, note
            kwargs.update(extra)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("kmua://")
        ):
            # kmua:// references read a file from the bot's own codebase
            # (read-only, same access as the read tool).
            rest = "/" + value[len("kmua://") :].lstrip("/")
            try:
                agent = await code_repo.get_code_agentfs()
                if agent is None:
                    return None, "Error: Code repository not initialized."
                raw = await agent.fs.read_file(rest)
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
            except Exception as e:
                return None, f"Error: {e}"
            extra, note = await _media_kwargs(method, key, value, raw)
            if note:
                return None, note
            kwargs.update(extra)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("work://")
        ):
            # work:// references read a file from this session's workspace.
            rest = "/" + value[len("work://") :].lstrip("/")
            try:
                raw = await workspace.read_file_bytes(_session_key(ctx), rest)
            except Exception as e:
                return None, f"Error: {e}"
            extra, note = await _media_kwargs(method, key, value, raw)
            if note:
                return None, note
            kwargs.update(extra)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith("sandbox://")
        ):
            # sandbox:// references read a file from this session's shell
            # sandbox (same symlink-guarded access as the io tools).
            try:
                raw = await io.read_bytes(value, ctx)
            except Exception as e:
                return None, f"Error: {e}"
            extra, note = await _media_kwargs(method, key, value, raw)
            if note:
                return None, note
            kwargs.update(extra)
        elif (
            key in _MEDIA_FIELDS
            and isinstance(value, str)
            and value.startswith(("http://", "https://"))
        ):
            # Media URLs are downloaded through the SSRF-guarded client so
            # pyrogram never fetches an arbitrary address itself. The in-memory
            # file must carry a .name so pyrogram can infer type and file name
            # (its docs require file-like objects to set ".name").
            try:
                # Media may be a whole video or archive; the safe_http default of
                # 20 MB is a browsing cap, too small here. Fetches are still
                # SSRF-guarded by that client.
                raw = await safe_download_bytes(value, max_bytes=_MAX_MEDIA_BYTES)
            except UnsafeUrlError as e:
                return None, f"Error: {e}"
            except Exception as e:
                return (
                    None,
                    f"Error: Failed to download {key}: {e.__class__.__name__}",
                )
            extra, note = await _media_kwargs(method, key, value, raw)
            if note:
                return None, note
            kwargs.update(extra)
        elif key in _MEDIA_FIELDS:
            return None, (
                f"Error: {key} must be an http(s) URL, a work:// file reference "
                "or a kmua:// codebase file."
            )
        else:
            kwargs[key] = value
    if method == "sendReaction" and "message_id" not in kwargs:
        # No target given: react to the message being answered. That is the
        # only id this tool can vouch for, so the common case never depends on
        # an id the model had to produce.
        kwargs["message_id"] = ctx.deps.message.id
    return kwargs, None


# Fallback extensions per method when the URL carries no recognizable one.
_DEFAULT_MEDIA_EXT: dict[str, str] = {
    "sendPhoto": ".jpg",
    "sendDocument": ".bin",
    "sendAudio": ".mp3",
    "sendVideo": ".mp4",
    "sendVoice": ".ogg",
    "sendAnimation": ".gif",
    "sendVideoNote": ".mp4",
}


_markup_allows_webapp: ContextVar[bool] = ContextVar(
    "kmua_markup_allows_webapp", default=False
)


def _build_markup(raw: Any) -> tuple[Any, str | None]:
    """Build a pyrogram reply_markup from a small JSON description.

    Shape: {"kind": "inline"|"reply"|"remove", "rows": [[button, ...], ...]}
    A button is {"text": str, "url"?: str, "web_app"?: str, "callback_data"?: str,
    "switch_inline_query"?: str}. Exactly one action field is required; a plain
    button with only text is rejected because Telegram would ignore it.
    """
    if raw is None or (isinstance(raw, str) and raw.strip().lower() in ("none", "remove")):
        return None, None
    if not isinstance(raw, dict):
        return None, "Error: reply_markup must be an object."
    kind = str(raw.get("kind") or "inline").lower()
    if kind in ("remove", "none"):
        return None, None
    rows = raw.get("rows")
    if not isinstance(rows, list) or not rows:
        return None, "Error: reply_markup.rows must be a non-empty list of rows."

    def build_button(spec: Any) -> Any:
        if not isinstance(spec, dict) or not str(spec.get("text") or "").strip():
            raise ValueError("each button needs a text")
        text = str(spec["text"])
        if spec.get("web_app"):
            return pyrogram.types.InlineKeyboardButton(
                text, web_app=pyrogram.types.WebAppInfo(
                    url=str(spec["web_app"]),
                )
            )
        if spec.get("url"):
            return pyrogram.types.InlineKeyboardButton(text, url=str(spec["url"]))
        if spec.get("callback_data"):
            return pyrogram.types.InlineKeyboardButton(
                text, callback_data=str(spec["callback_data"])
            )
        if spec.get("switch_inline_query") is not None:
            return pyrogram.types.InlineKeyboardButton(
                text, switch_inline_query=str(spec["switch_inline_query"])
            )
        if kind == "reply":
            return pyrogram.types.KeyboardButton(text)
        raise ValueError(f"button '{text}' has no action (url/web_app/callback_data)")

    try:
        built_rows = [[build_button(b) for b in row] for row in rows]
    except (TypeError, ValueError) as e:
        return None, f"Error: {e}"
    if any(
        getattr(b, "web_app", None) is not None for row in built_rows for b in row
    ) and not _markup_allows_webapp.get():
        return None, (
            "Error: 'web_app' buttons only work in a private chat with the bot; "
            "Telegram rejects them in groups. Use 'url' for a plain link button."
        )
    if kind == "reply":
        return (
            pyrogram.types.ReplyKeyboardMarkup(built_rows, resize_keyboard=True),
            None,
        )
    return pyrogram.types.InlineKeyboardMarkup(built_rows), None


def _media_name(method: str, url: str) -> str:
    """File name for a media reference, using the method's default extension."""
    from urllib.parse import unquote, urlparse

    if url.startswith("work://"):
        path_part = url[len("work://") :].lstrip("/")
    elif url.startswith(("http://", "https://")):
        path_part = unquote(urlparse(url).path)
    else:
        path_part = url
    name = path_part.rsplit("/", 1)[-1]
    if not name or name in (".", ".."):
        name = "file"
    if "." not in name:
        # No extension: fall back to the method's default so pyrogram can
        # infer the media type. Any explicit extension is kept as-is.
        name += _DEFAULT_MEDIA_EXT.get(method, ".bin")
    return name


_UPLOAD_HINT = (
    "The file is {size} MB, above Telegram's 50 MB bot limit, so it was "
    "uploaded instead: {url}\nSend this link to the user with a sendMessage "
    "call (a 'url' button is fine too). Host: {host}."
)


async def _media_kwargs(
    method: str, field: str, url: str, raw: bytes
) -> tuple[dict[str, Any] | None, str | None]:
    """Return {field: payload} for a send, or an upload-link instruction.

    Files above Telegram's bot upload cap cannot be sent as attachments; they
    are uploaded to a public host and the caller is told to send the link.
    """
    if len(raw) > UPLOAD_THRESHOLD_BYTES:
        try:
            link, host = await upload_file(_media_name(method, url), raw)
        except UploadError as e:
            return None, (
                f"Error: the file is {len(raw) / 1048576:.1f} MB, over "
                f"Telegram's 50 MB bot limit, and uploading it failed: {e}. "
                "Tell the user the file could not be delivered."
            )
        size = f"{len(raw) / 1048576:.1f}"
        return None, _UPLOAD_HINT.format(size=size, url=link, host=host)
    return {field: _named_media(method, url, raw)}, None


def _named_media(method: str, url: str, raw: bytes) -> BytesIO:
    """Wrap bytes in a BytesIO carrying a filename for pyrogram.

    url is an http(s) URL, a work:// reference or a plain file name.
    """
    media = BytesIO(raw)
    media.name = _media_name(method, url)
    return media


async def tg(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    params: dict[str, Any] = {},
) -> str:
    """Call a Telegram method, using Telegram Bot API naming.

    chat_id is optional: omit it for the current chat, or pass the current
    chat id or current user id. Other targets are rejected.

    Standard methods (params follow Bot API field names; chat_id is accepted by all):
    - sendPhoto: photo (http(s) URL, work:// or kmua:// reference), caption, has_spoiler, reply_to_message_id
    - sendDocument: document (http(s) URL or a work:// / kmua:// reference) OR content (plain text made into the document), plus file_name, caption, reply_to_message_id
    - sendReaction: emoji; message_id is optional (omit it to react to the message being answered)
    - sendPoll: question, options (2-8 strings), is_anonymous, allows_multiple_answers, reply_to_message_id
    - sendDice: emoji (🎲 🎯 🎳 🎰 🎲 variants)
    - sendAudio / sendVideo / sendVoice / sendAnimation: the media field, caption, reply_to_message_id
    - sendMessage: text, parse_mode (HTML / MarkdownV2), disable_web_page_preview, reply_to_message_id

    Media fields accept a public http(s) URL, a work:// file reference from this chat's workspace, or a kmua:// codebase file.
    Files above Telegram's 50 MB bot upload limit are uploaded to catbox/gofile
    automatically and the tool returns the link with instructions: send that
    link to the user with sendMessage (or as a 'url' button).

    reply_markup (accepted by every send*/edit* method) is a JSON object:
      {"kind": "inline", "rows": [[{"text": "Open game", "web_app": "https://..."}]]}
      {"kind": "inline", "rows": [[{"text": "Site", "url": "https://..."},
                                    {"text": "Pick", "callback_data": "x"}]]}
      {"kind": "reply",  "rows": [[{"text": "Yes"}, {"text": "No"}]]}
      pass "remove" to strip an existing keyboard.
    A button needs exactly one of url / web_app / callback_data / switch_inline_query
    (reply keyboards take plain text buttons). web_app only works in private chats.

    Also available: editMessageText, editMessageReplyMarkup, editMessageCaption,
    deleteMessage, copyMessage, forwardMessage, pinChatMessage, unpinChatMessage,
    sendLocation, sendVenue, sendContact, sendMediaGroup, sendChatAction,
    sendVideoNote, sendGame (game_short_name), setGameScore.

    kmua extensions:
    - scheduleMessage: text, schedule_time (ISO 8601, must be in the future).
    - blockUser: duration_minutes (1-10080), reason (optional).

    Note: your text output is automatically sent as a reply to the current user --
          you do not need `sendMessage` for normal replies. Use this tool only when you need some extra message sending beyond the default reply (e.g. reply to others, second message).

    Example: tg("sendPoll", {"question": "Lunch?", "options": ["noodles", "rice"]})
    Example with target: tg("sendMessage", {"chat_id": <current_user_id>, "text": "..."})
    """
    if ctx.deps.message is None or ctx.deps.message.id is None:
        return "Error: Current message context is unavailable."

    target_params = dict(params)
    target_chat_id, error = _resolve_chat_id(ctx, target_params)
    if error:
        return error
    assert target_chat_id is not None

    if method in _KMUA_EXTENSIONS:
        return await _call_kmua_extension(ctx, method, target_params, target_chat_id)
    if method not in _METHODS:
        return f"Error: Unknown method: {method}. Supported: {_method_list()}."

    kwargs, error = await _convert_params(ctx, method, target_params)
    if error:
        return error
    assert kwargs is not None
    client_method = _METHODS[method][0]
    try:
        result = await getattr(ctx.deps.client, client_method)(
            chat_id=target_chat_id, **kwargs
        )
    except pyrogram.errors.MessageIdInvalid:
        logger.error(f"tg {method} error: target message not in this chat")
        if method == "sendReaction":
            return (
                "Error: sendReaction target is not a message of this chat. "
                "Omit message_id to react to the message being answered."
            )
        return f"Error: {method} failed: MessageIdInvalid"
    except Exception as e:
        logger.error(f"tg {method} error: {e.__class__.__name__}: {e}")
        return f"Error: {method} failed: {e.__class__.__name__}"
    message_id = getattr(result, "message_id", None)
    if message_id is None:
        message_id = getattr(result, "id", None)
    # The roll (or poll id) only exists in the returned message; returning just
    # "sent" leaves the model unable to answer "what did I roll?".
    dice = getattr(result, "dice", None)
    detail = ""
    if dice is not None:
        from ..input_format import _dice_text

        detail = " " + _dice_text(dice)
    if (
        target_chat_id == ctx.deps.chat_id
        and (method.startswith("send") or method in ("copyMessage", "forwardMessage"))
        and method not in ("sendChatAction", "sendReaction")
    ):
        turn_tokens.mark_content_sent()
    if message_id is not None:
        return f"{method} sent (message_id={message_id}).{detail}"
    return f"{method} OK.{detail}"


__all__ = ["tg"]
