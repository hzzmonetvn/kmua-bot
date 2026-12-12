"""Extract text from a Telegram attachment on the remote SSH sandbox.

Each read uses a temporary workspace, including on a VM that persists across
SSH connections. The bot host does not unpack or parse the attachment.
"""

from __future__ import annotations

import base64
import mimetypes
import shlex
from pathlib import Path

from pydantic_ai import ModelRetry, RunContext
from pyrogram.types import Message

from kmua.config import app_config
from kmua.logger import logger

from .. import datatype
from . import sandbox_session

# Files above this are streamed to the VM in chunks rather than one base64 blob.
_CHUNK_BYTES = 512 * 1024
_MAX_FILE_BYTES = 64 * 1024 * 1024


def _document_source(ctx: RunContext[datatype.ContextDeps]) -> Message | None:
    deps = ctx.deps
    message = deps.message
    if (
        message is None or deps.is_guest_mode or message.sender_chat is not None
        or message.chat is None or message.chat.id != deps.chat_id
    ):
        return None
    if deps.callback_user is not None and (message.from_user is None or not message.from_user.is_bot):
        return None
    caller = deps.callback_user or message.from_user
    if caller is None or caller.is_bot or caller.id != deps.user_id or caller.id <= 0:
        return None
    if message.document is not None:
        return message
    reply = message.reply_to_message
    if reply is not None and reply.document is not None and reply.chat is not None and reply.chat.id == deps.chat_id:
        return reply
    return None


def _truncate(text: str) -> str:
    limit = max(500, app_config.agent_sandbox_output_max_chars)
    if len(text) > limit:
        return text[:limit] + f"\n...[truncated at {limit} chars]"
    return text


def _classify(file_name: str, mime_type: str | None) -> str:
    """Pick the extraction strategy for this file."""
    name = file_name.lower()
    clean = (mime_type or "").split(";")[0].strip().lower()
    if not clean:
        clean = mimetypes.guess_type(name)[0] or ""

    if clean.startswith("text/") or name.endswith(
        (".txt", ".md", ".log", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml",
         ".ini", ".conf", ".env", ".sql", ".xml", ".html", ".htm")
    ):
        return "text"
    if name.endswith((".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".c", ".cpp",
                      ".h", ".hpp", ".java", ".kt", ".php", ".rb", ".lua", ".sh",
                      ".bash", ".zsh", ".css", ".vue", ".swift", ".m", ".pl")):
        return "text"
    if clean == "application/pdf" or name.endswith(".pdf"):
        return "pdf"
    if name.endswith((".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub")):
        return "office"
    if name.endswith(".doc"):
        return "doc"
    if clean.startswith("image/") or name.endswith(
        (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".heic")
    ):
        return "image"
    if name.endswith((".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2",
                      ".tar.xz", ".txz", ".7z", ".rar", ".gz", ".bz2", ".xz")):
        return "archive"
    if clean.startswith(("audio/", "video/")) or name.endswith(
        (".mp3", ".wav", ".ogg", ".m4a", ".flac", ".mp4", ".mkv", ".webm", ".mov")
    ):
        return "av"
    if name.endswith((".sqlite", ".sqlite3", ".db")):
        return "sqlite"
    return "binary"


def _extract_script(strategy: str, remote_path: str) -> str:
    """Build the in-VM script that turns the uploaded file into text."""
    p = shlex.quote(remote_path)
    head = "if (set -o pipefail) 2>/dev/null; then set -o pipefail; fi\n"

    if strategy == "text":
        return head + (
            f"file -b {p}\n"
            f"echo '--- content ---'\n"
            f"head -c 400000 {p}\n"
        )

    if strategy == "pdf":
        return head + (
            "command -v pdftotext >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq poppler-utils) >/dev/null 2>&1\n"
            f"echo '--- pdftotext ---'\n"
            f"pdftotext -layout {p} - 2>&1 | head -c 400000\n"
        )

    if strategy == "office":
        return head + (
            "command -v pandoc >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq pandoc) >/dev/null 2>&1\n"
            f"echo '--- pandoc ---'\n"
            f"pandoc {p} -t plain 2>&1 | head -c 400000\n"
        )

    if strategy == "doc":
        return head + (
            "command -v antiword >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq antiword) >/dev/null 2>&1\n"
            f"echo '--- antiword ---'\n"
            f"antiword {p} 2>&1 | head -c 400000\n"
        )

    if strategy == "archive":
        return head + (
            f"echo '--- listing ---'\n"
            f"case {p} in\n"
            f"  *.zip) unzip -l {p} 2>&1 | head -80 ;;\n"
            f"  *.7z)  (command -v 7z >/dev/null || (apt-get update -qq && apt-get install -y -qq p7zip-full) >/dev/null 2>&1); 7z l {p} 2>&1 | head -80 ;;\n"
            f"  *.rar) (command -v unrar >/dev/null || (apt-get update -qq && apt-get install -y -qq unrar-free) >/dev/null 2>&1); unrar l {p} 2>&1 | head -80 ;;\n"
            f"  *)     tar -tvf {p} 2>&1 | head -80 ;;\n"
            f"esac\n"
            f"echo '--- text files inside ---'\n"
            f"d=$(mktemp -d); case {p} in *.zip) unzip -q {p} -d \"$d\" ;;\n"
            f"  *.7z) 7z x -y -o\"$d\" {p} >/dev/null 2>&1 ;;\n"
            f"  *)    tar -xf {p} -C \"$d\" 2>/dev/null ;;\n"
            f"esac\n"
            f"find \"$d\" -type f -size -2M | head -40 | while read -r f; do\n"
            f"  if file -b --mime \"$f\" | grep -q 'text/'; then\n"
            f"    echo \"### $f\"; head -c 8000 \"$f\"; echo; fi\n"
            f"done\n"
        )

    if strategy == "sqlite":
        return head + (
            "command -v sqlite3 >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq sqlite3) >/dev/null 2>&1\n"
            f"echo '--- schema ---'\n"
            f"sqlite3 {p} '.tables' 2>&1 | head -40\n"
            f"sqlite3 {p} '.schema' 2>&1 | head -c 20000\n"
        )

    if strategy == "av":
        return head + (
            "command -v ffprobe >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq ffmpeg) >/dev/null 2>&1\n"
            f"echo '--- media info ---'\n"
            f"ffprobe -hide_banner {p} 2>&1 | head -60\n"
        )

    if strategy == "image":
        return head + (
            f"file -b {p}\n"
            f"echo '--- metadata ---'\n"
            "command -v exiftool >/dev/null || "
            "(apt-get update -qq && apt-get install -y -qq libimage-exiftool-perl) >/dev/null 2>&1\n"
            f"exiftool {p} 2>&1 | head -40\n"
        )

    return head + (
        f"file -b {p}\n"
        f"echo '--- strings ---'\n"
        f"strings -n 6 {p} 2>&1 | head -c 20000\n"
    )


async def _upload(script_prefix: str, data: bytes, remote_path: str) -> str:
    """Return a script that writes the file bytes to ``remote_path``."""
    encoded = base64.b64encode(data).decode("ascii")
    return (
        f"{script_prefix}"
        f"mkdir -p \"$(dirname {shlex.quote(remote_path)})\"\n"
        f"printf '%s' {shlex.quote(encoded)} | base64 -d > {shlex.quote(remote_path)}\n"
        f"ls -l {shlex.quote(remote_path)}\n"
    )


async def read_file_via_vm(
    ctx: RunContext[datatype.ContextDeps],
    question: str = "",
) -> str:
    """Read and analyse a file the user attached, using the remote SSH sandbox.

    Use this for PDFs, Office documents, archives, source files, databases,
    or media metadata. The attachment is uploaded to the sandbox, and the
    extracted text comes back so you can answer from it.

    Args:
        question: What the user wants to know about the file. Leave empty to get
            the extracted content itself.
    """
    from .control import _verified_owner

    source = _document_source(ctx)
    if source is None:
        raise ModelRetry("Hãy đính kèm file hoặc trả lời tin nhắn có file trong cùng chat.")
    document = source.document
    owner = _verified_owner(ctx)
    if not owner and not sandbox_session.hypervm_file_reader_enabled():
        raise ModelRetry("Đọc file qua hypervm.sh chưa được bật.")
    max_bytes = _MAX_FILE_BYTES if owner else 16 * 1024 * 1024

    size = document.file_size or 0
    if size > max_bytes or (not size and not owner):
        raise ModelRetry(f"Chỉ đọc file có kích thước đã biết, tối đa {max_bytes // 1024 // 1024} MB.")

    file_name = document.file_name or f"upload-{document.file_id[:8]}"
    strategy = _classify(file_name, document.mime_type)

    try:
        downloaded = await ctx.deps.client.download_media(
            message=source, in_memory=True
        )
    except Exception as e:
        raise ModelRetry(
            f"Tải file từ Telegram thất bại: {e.__class__.__name__}: {e}"
        ) from e
    if downloaded is None:
        raise ModelRetry("Tải file từ Telegram thất bại: bot không nhận được dữ liệu.")

    data = downloaded.getvalue() if hasattr(downloaded, "getvalue") else bytes(downloaded)
    if len(data) > max_bytes:
        raise ModelRetry(f"File vượt giới hạn {max_bytes // 1024 // 1024} MB.")
    # The SSH VM may persist. Isolate each upload, and never use a Telegram
    # filename as a path (archive dispatch only needs its suffix).
    suffix = "".join(Path(file_name).suffixes[-2:])
    remote_path = "./upload" + suffix
    prefix = (
        "(\nworkspace=$(mktemp -d) || exit 1\n"
        "trap 'rm -rf -- \"$workspace\"' EXIT\n"
        "cd \"$workspace\" || exit 1\n"
        "export TMPDIR=\"$workspace\" DEBIAN_FRONTEND=noninteractive\n"
        "echo '--- file ---'\n"
        f"printf '%s\\n' {shlex.quote(file_name)}\n"
    )
    script = await _upload(prefix, data, remote_path)
    script += _extract_script(strategy, remote_path) + "\n)\n"

    timeout = app_config.agent_sandbox_timeout
    run_script = sandbox_session.run_script if owner else sandbox_session.run_hypervm_file_script
    try:
        result = await run_script(script, timeout)
    except TimeoutError as e:
        return f"Đọc file bị dừng: {e}"
    except sandbox_session.VmBusy as e:
        return f"VM đang bận: {e}"
    except sandbox_session.SandboxUnavailable as e:
        return f"Sandbox không khả dụng: {e}"
    except Exception as e:
        logger.error(f"read_file_via_vm error: {e.__class__.__name__}: {e}")
        return f"Lỗi đọc file qua VM.\n{e.__class__.__name__}: {e}"

    body = _truncate(result.output) if result.output.strip() else "(không trích được nội dung)"
    header = (
        f"[{file_name} · {strategy} · {size / 1024:.0f} KB · "
        f"VM {result.elapsed:.1f}s · exit {result.exit_status}]"
    )
    if question:
        header += f"\nCâu hỏi của user: {question}"
    return f"{header}\n\n{body}"


__all__ = [
    "read_file_via_vm",
]
