import json
from typing import Any
import aiohttp
from pydantic_ai import ModelRetry, RunContext

from waku.config import app_config
from waku.logger import logger
from .. import datatype

_SPEC_CACHE: dict[str, Any] | None = None


async def _get_spec() -> dict[str, Any]:
    global _SPEC_CACHE
    if _SPEC_CACHE is not None:
        return _SPEC_CACHE

    url = f"{app_config.agent_omniroute_api_url.rstrip('/')}/api/openapi/spec"
    headers = {"User-Agent": "Mozilla/5.0"}
    if app_config.agent_omniroute_token:
        headers["Authorization"] = f"Bearer {app_config.agent_omniroute_token}"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    _SPEC_CACHE = await resp.json()
                    return _SPEC_CACHE
                else:
                    logger.warning(f"Failed to fetch OmniRoute spec: HTTP {resp.status}")
    except Exception as e:
        logger.warning(f"Error fetching OmniRoute spec: {e}")

    return {}


def _is_owner(ctx: RunContext[datatype.ContextDeps]) -> bool:
    from .control import _verified_owner

    return _verified_owner(ctx)


async def search_omniroute_api(
    ctx: RunContext[datatype.ContextDeps],
    query: str,
    max_results: int = 15,
) -> str:
    """Search available OmniRoute API endpoints by keyword (e.g. 'memory', 'playground', 'models', 'providers').
    Restricted to bot owner only (@Hzzmonet / 5523842976).

    Args:
        query: Search term for endpoints, paths, or summaries.
        max_results: Max endpoints to return (1-30).
    """
    if not _is_owner(ctx):
        logger.warning(
            f"Unauthorized search_omniroute_api attempt by user {ctx.deps.user_id} in chat {ctx.deps.chat_id}"
        )
        return "Từ chối quyền: Bạn không có quyền truy cập hoặc tra cứu OmniRoute API. Chỉ duy nhất owner @Hzzmonet (5523842976) mới có quyền này."

    spec = await _get_spec()
    endpoints = spec.get("endpoints", [])
    if not endpoints:
        return "No OpenAPI spec loaded or OmniRoute API is unavailable."

    q = query.lower()
    matches = []
    for ep in endpoints:
        path = ep.get("path", "")
        summary = ep.get("summary", "")
        tags = " ".join(ep.get("tags", []))
        if q in path.lower() or q in summary.lower() or q in tags.lower():
            matches.append(f"{ep.get('method', 'GET')} {path} - {summary}")
            if len(matches) >= max_results:
                break

    if not matches:
        return f"No endpoints found matching {query!r}."

    return "Matching OmniRoute endpoints:\n" + "\n".join(matches)


async def call_omniroute_api(
    ctx: RunContext[datatype.ContextDeps],
    method: str,
    path: str,
    query_params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> str:
    """Execute an OmniRoute API endpoint with management authorization.

    Args:
        method: HTTP method (GET, POST, PUT, DELETE, PATCH).
        path: API path starting with /api/ (e.g. /api/memory, /api/playground/presets).
        query_params: Optional URL query parameters.
        body: Optional JSON body payload for POST/PUT/PATCH requests.
    """
    if not _is_owner(ctx):
        raise PermissionError(
            "Access denied: Only the bot owner (@Hzzmonet / 5523842976) has permission to call OmniRoute infrastructure APIs."
        )

    clean_method = method.upper().strip()
    if not path.startswith("/"):
        path = "/" + path
    if not path.startswith("/api/") or path.startswith("//"):
        return "Invalid path: OmniRoute infrastructure API endpoints must start with '/api/'."

    url = f"{app_config.agent_omniroute_api_url.rstrip('/')}{path}"
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if app_config.agent_omniroute_token:
        headers["Authorization"] = f"Bearer {app_config.agent_omniroute_token}"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method=clean_method,
                url=url,
                params=query_params,
                json=body if body and clean_method in ("POST", "PUT", "PATCH", "DELETE") else None,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text)
                    formatted = json.dumps(data, indent=2, ensure_ascii=False)
                    if len(formatted) > 3000:
                        formatted = formatted[:3000] + "\n...[truncated]"
                    return f"HTTP {resp.status}:\n{formatted}"
                except Exception:
                    return f"HTTP {resp.status}:\n{text[:2000]}"
    except Exception as e:
        logger.error(f"call_omniroute_api error: {e}")
        raise ModelRetry(f"API call failed: {e}")


__all__ = ["search_omniroute_api", "call_omniroute_api"]
