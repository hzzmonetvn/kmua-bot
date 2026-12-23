"""9router gateway tools (owner-only).

9router exposes an OpenAI-compatible gateway at ``agent_9router_api_url``. Unlike
the OmniRoute admin API this replaces, it has no OpenAPI spec endpoint, so the
tools here are built around what the gateway actually serves:

- ``GET  /api/health``            gateway liveness
- ``GET  /v1/models[/<kind>]``    catalog for chat, image, tts, stt, embedding, web
- ``POST /v1/chat/completions``   raw completion against any catalog model

Every tool refuses anyone but the verified owner: the gateway sits on
``api.hzzmonet.io.vn``/localhost and holds upstream provider credentials, so a
group member must never be able to read the catalog or spend the quota.
"""

import json
from typing import Any

import aiohttp
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.usage import RunUsage

from kmua.config import app_config
from kmua.logger import logger

from .. import datatype, turn_tokens

_MAX_RESPONSE_CHARS = 4000
_MODEL_KINDS = {"chat", "image", "tts", "stt", "embedding", "web", "image-to-text"}


def _base_url() -> str:
    return app_config.agent_9router_api_url.rstrip("/")


def _headers() -> dict[str, str]:
    headers = {"User-Agent": "Mozilla/5.0"}
    if app_config.agent_9router_token:
        headers["Authorization"] = f"Bearer {app_config.agent_9router_token}"
    return headers


def _deny(reason: str) -> str:
    return f"Từ chối quyền: {reason}"


def _is_owner(ctx: RunContext[datatype.ContextDeps]) -> bool:
    from .control import _verified_owner

    return _verified_owner(ctx)


def _truncate(text: str) -> str:
    if len(text) > _MAX_RESPONSE_CHARS:
        return text[:_MAX_RESPONSE_CHARS] + f"\n...[truncated at {_MAX_RESPONSE_CHARS} chars]"
    return text


async def _request(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, str]:
    url = f"{_base_url()}{path}"
    async with aiohttp.ClientSession() as session:
        async with session.request(
            method,
            url,
            json=payload,
            headers={**_headers(), "Content-Type": "application/json"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            return resp.status, await resp.text()


def _owner_error(exc: Exception) -> str:
    """Full error text for the owner; they need the real cause to fix it."""
    return f"{exc.__class__.__name__}: {exc}"


async def nine_router_status(ctx: RunContext[datatype.ContextDeps]) -> str:
    """Check whether the 9router gateway is up and which base URL the bot uses.

    Owner only.
    """
    if not _is_owner(ctx):
        return _deny("chỉ owner @Hzzmonet mới được kiểm tra gateway 9router.")
    try:
        status, body = await _request("GET", "/api/health", timeout=10)
    except Exception as e:
        logger.error(f"nine_router_status failed: {_owner_error(e)}")
        return f"Không gọi được 9router tại {_base_url()}\n{_owner_error(e)}"
    return f"9router: {_base_url()}\nHTTP {status}\n{_truncate(body)}"


async def nine_router_models(
    ctx: RunContext[datatype.ContextDeps],
    kind: str = "chat",
    query: str | None = None,
    limit: int = 40,
) -> str:
    """List 9router catalog models, optionally filtered by substring.

    Args:
        kind: chat, image, tts, stt, embedding, web, or image-to-text.
        query: Optional case-insensitive substring to filter model ids.
        limit: Max model ids to return (1-200).
    """
    if not _is_owner(ctx):
        return _deny("chỉ owner @Hzzmonet mới được xem danh mục model 9router.")
    if kind not in _MODEL_KINDS:
        return f"kind không hợp lệ: {kind}. Hợp lệ: {', '.join(sorted(_MODEL_KINDS))}."
    path = "/v1/models" if kind == "chat" else f"/v1/models/{kind}"
    try:
        status, body = await _request("GET", path, timeout=45)
    except Exception as e:
        logger.error(f"nine_router_models failed: {_owner_error(e)}")
        return f"Không lấy được danh mục model.\n{_owner_error(e)}"
    if status != 200:
        return f"9router trả HTTP {status} cho {path}\n{_truncate(body)}"

    try:
        ids = [m["id"] for m in json.loads(body).get("data", []) if m.get("id")]
    except Exception as e:
        return f"Không đọc được JSON danh mục model.\n{_owner_error(e)}\n{_truncate(body)}"

    total = len(ids)
    if query:
        needle = query.lower()
        ids = [i for i in ids if needle in i.lower()]
    limit = max(1, min(limit, 200))
    shown = ids[:limit]
    header = f"9router {kind}: {len(ids)}/{total} model khớp {query!r}" if query else (
        f"9router {kind}: {total} model"
    )
    footer = "" if len(shown) == len(ids) else f"\n...(+{len(ids) - len(shown)} nữa)"
    return f"{header}\n" + "\n".join(shown) + footer


async def nine_router_chat(
    ctx: RunContext[datatype.ContextDeps],
    model: str,
    prompt: str,
    max_tokens: int = 512,
) -> str:
    """Run one raw completion through 9router against any catalog model.

    Use this to verify a model works before switching the bot's chat model to it.

    Args:
        model: Full catalog id, e.g. "cx/codex-auto-review" or "cx/gpt-6-luna".
        prompt: User message to send.
        max_tokens: Completion cap (1-4096).
    """
    if not _is_owner(ctx):
        return _deny("chỉ owner @Hzzmonet mới được gọi model qua 9router.")
    if not model.strip():
        return "model không được để trống."
    max_tokens = max(1, min(max_tokens, 4096))
    payload = {
        "model": model.strip(),
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    try:
        status, body = await _request(
            "POST", "/v1/chat/completions", payload=payload, timeout=120
        )
    except Exception as e:
        logger.error(f"nine_router_chat failed: {_owner_error(e)}")
        raise ModelRetry(f"9router chat thất bại.\n{_owner_error(e)}")
    if status != 200:
        return f"9router HTTP {status} cho {model}\n{_truncate(body)}"

    try:
        data = json.loads(body)
        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        turn_tokens.record(
            RunUsage(
                requests=1,
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
            )
        )
    except Exception as e:
        return f"Không đọc được JSON completion.\n{_owner_error(e)}\n{_truncate(body)}"
    return (
        f"model: {data.get('model') or model}\n"
        f"usage: {json.dumps(usage, ensure_ascii=False)}\n\n"
        f"{_truncate(content)}"
    )


__all__ = ["nine_router_status", "nine_router_models", "nine_router_chat"]
