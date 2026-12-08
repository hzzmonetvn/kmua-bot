"""Owner-only GitHub tools driven by a dedicated bot account.

The bot gets its own GitHub identity (a separate account with a fine-grained
token limited to the repos it should touch) rather than reusing the operator's.
Every tool here refuses when no token is configured, so an unconfigured bot
cannot accidentally act as anyone.

Read operations are open to the owner; anything that writes to a repo is
gated behind the same owner check and reports the real API error rather than a
generic failure.
"""

from __future__ import annotations

import aiohttp
from pydantic_ai import ModelRetry, RunContext

from kmua.config import app_config
from kmua.logger import logger

from .. import datatype

_TIMEOUT_SECONDS = 30
_MAX_BODY_CHARS = 6000


def _ensure_owner(ctx: RunContext[datatype.ContextDeps]) -> None:
    from .control import _verified_owner

    if not _verified_owner(ctx):
        raise ModelRetry("Chỉ owner của bot mới dùng được công cụ GitHub.")


def github_account_instructions(ctx: RunContext[datatype.ContextDeps]) -> str:
    from .control import _verified_owner

    if not _verified_owner(ctx):
        return ""
    if not app_config.agent_github_token:
        return "[GitHub] No bot token is configured; authenticated GitHub tools are unavailable."
    login = app_config.agent_github_user.strip()
    account = f"Configured login: {login}. " if login else ""
    return (
        f"[GitHub] The bot's own GitHub token is configured. {account}"
        "Use the GitHub tools for authenticated requests; call github_whoami to verify "
        "the actual login when asked or when identity matters. Never infer it from chat "
        "history, ask for the token in chat, or try to retrieve it through the sandbox."
    )


def _api_url(path: str) -> str:
    base = (app_config.agent_github_api_url or "https://api.github.com").rstrip("/")
    return f"{base}/{path.lstrip('/')}"


def _headers() -> dict[str, str]:
    token = app_config.agent_github_token
    if not token:
        raise ModelRetry(
            "Bot chưa được cấu hình tài khoản GitHub: đặt agent_github_token "
            "trong settings.toml."
        )
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "waku-bot",
    }


async def _request(
    method: str, path: str, *, json_body: dict | None = None, params: dict | None = None
) -> tuple[bool, object]:
    """Return ``(ok, payload)``; payload is parsed JSON or an error string."""
    try:
        headers = _headers()
    except ModelRetry as e:
        return False, str(e)
    url = _api_url(path)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SECONDS),
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    # Surface GitHub's own message; "403" alone cannot be acted on.
                    detail = text[:800] if text else "(empty body)"
                    return False, f"HTTP {resp.status} {resp.reason}: {detail}"
                if not text:
                    return True, {}
                try:
                    return True, await resp.json(content_type=None)
                except Exception:
                    return True, text
    except TimeoutError:
        return False, f"GitHub không phản hồi trong {_TIMEOUT_SECONDS}s."
    except Exception as e:
        logger.error(f"github {method} {path} failed: {e.__class__.__name__}: {e}")
        return False, f"{e.__class__.__name__}: {e}"


async def github_whoami(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Show which GitHub account the bot is acting as."""
    _ensure_owner(ctx)
    ok, data = await _request("GET", "/user")
    if not ok:
        return f"Không xác định được tài khoản GitHub: {data}"
    if not isinstance(data, dict):
        return f"Phản hồi không mong đợi: {data}"
    return (
        f"Tài khoản GitHub của bot: {data.get('login')} "
        f"({data.get('name') or 'no name'}), "
        f"public repos: {data.get('public_repos')}"
    )


async def github_list_repos(
    ctx: RunContext[datatype.ContextDeps], limit: int = 20
) -> str:
    """List repositories the bot account can see, most recently pushed first.

    Args:
        limit: How many repositories to show (1-50).
    """
    _ensure_owner(ctx)
    limit = max(1, min(limit, 50))
    ok, data = await _request(
        "GET", "/user/repos", params={"per_page": limit, "sort": "pushed"}
    )
    if not ok:
        return f"Lấy danh sách repo thất bại: {data}"
    if not isinstance(data, list):
        return f"Phản hồi không mong đợi: {data}"
    if not data:
        return "Tài khoản bot chưa có repo nào."
    lines = [f"Repo của {app_config.agent_github_user or 'bot'} ({len(data)}):"]
    for repo in data:
        lines.append(
            f"- {repo.get('full_name')} ({'private' if repo.get('private') else 'public'})"
            f" · {repo.get('default_branch')} · {repo.get('open_issues_count')} issues"
        )
    return "\n".join(lines)


async def github_read_file(
    ctx: RunContext[datatype.ContextDeps], repo: str, path: str, ref: str = ""
) -> str:
    """Read a text file from a repository.

    Args:
        repo: Repository as "owner/name".
        path: Path inside the repository, e.g. "README.md".
        ref: Branch, tag or commit. Empty uses the default branch.
    """
    _ensure_owner(ctx)
    params = {"ref": ref} if ref else None
    ok, data = await _request(
        "GET", f"/repos/{repo}/contents/{path.lstrip('/')}", params=params
    )
    if not ok:
        return f"Đọc file thất bại: {data}"
    if not isinstance(data, dict):
        return f"Phản hồi không mong đợi: {data}"
    import base64

    encoded = data.get("content") or ""
    try:
        decoded = base64.b64decode(encoded).decode("utf-8", errors="replace")
    except Exception as e:
        return f"Không giải mã được nội dung: {e.__class__.__name__}: {e}"
    if len(decoded) > _MAX_BODY_CHARS:
        decoded = decoded[:_MAX_BODY_CHARS] + "\n…[truncated]"
    return (
        f"[{repo}/{path} @ {data.get('sha', '')[:8]} · {data.get('size')} bytes]\n\n"
        f"{decoded}"
    )


async def github_search_code(
    ctx: RunContext[datatype.ContextDeps], query: str, limit: int = 10
) -> str:
    """Search code across repositories the bot account can reach.

    Args:
        query: GitHub code search query, e.g. "repo:owner/name def main".
        limit: Maximum results (1-30).
    """
    _ensure_owner(ctx)
    ok, data = await _request(
        "GET",
        "/search/code",
        params={"q": query, "per_page": max(1, min(limit, 30))},
    )
    if not ok:
        return f"Tìm code thất bại: {data}\nLưu ý: GitHub code search cần quyền phù hợp trên token."
    if not isinstance(data, dict):
        return f"Phản hồi không mong đợi: {data}"
    items = data.get("items") or []
    if not items:
        return f"Không tìm thấy code cho: {query}"
    lines = [f"{data.get('total_count', len(items))} kết quả cho: {query}"]
    for item in items:
        lines.append(f"- {item.get('repository', {}).get('full_name')}/{item.get('path')}")
        lines.append(f"  {item.get('html_url')}")
    return "\n".join(lines)


async def github_list_issues(
    ctx: RunContext[datatype.ContextDeps], repo: str, state: str = "open", limit: int = 15
) -> str:
    """List issues in a repository.

    Args:
        repo: Repository as "owner/name".
        state: "open", "closed" or "all".
        limit: Maximum issues to show (1-50).
    """
    _ensure_owner(ctx)
    if state not in ("open", "closed", "all"):
        state = "open"
    ok, data = await _request(
        "GET",
        f"/repos/{repo}/issues",
        params={"state": state, "per_page": max(1, min(limit, 50))},
    )
    if not ok:
        return f"Lấy issues thất bại: {data}"
    if not isinstance(data, list):
        return f"Phản hồi không mong đợi: {data}"
    if not data:
        return f"Không có issue nào ({state}) trong {repo}."
    lines = [f"Issues ({state}) trong {repo}:"]
    for issue in data:
        kind = "PR" if issue.get("pull_request") else "issue"
        lines.append(
            f"- #{issue.get('number')} [{kind}] {issue.get('title')} "
            f"({issue.get('state')}, {issue.get('comments')} comments)"
        )
    return "\n".join(lines)


async def github_create_issue(
    ctx: RunContext[datatype.ContextDeps],
    repo: str,
    title: str,
    body: str = "",
) -> str:
    """Open an issue in a repository.

    Args:
        repo: Repository as "owner/name".
        title: Issue title.
        body: Issue body in Markdown.
    """
    _ensure_owner(ctx)
    if not title.strip():
        return "Tiêu đề issue không được để trống."
    ok, data = await _request(
        "POST", f"/repos/{repo}/issues", json_body={"title": title, "body": body}
    )
    if not ok:
        return f"Tạo issue thất bại: {data}"
    if not isinstance(data, dict):
        return f"Phản hồi không mong đợi: {data}"
    return f"Đã tạo issue #{data.get('number')}: {data.get('html_url')}"


__all__ = [
    "github_account_instructions",
    "github_create_issue",
    "github_list_issues",
    "github_list_repos",
    "github_read_file",
    "github_search_code",
    "github_whoami",
]
