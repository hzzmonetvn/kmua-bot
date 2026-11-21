from __future__ import annotations

import json
from http.cookies import SimpleCookie
from typing import Any

from waku.logger import logger


def parse_zalo_cookie(cookie_raw: str | dict[str, Any] | None) -> dict[str, str]:
    """Parse raw cookie string (HTTP format or JSON) into a key-value dictionary."""
    if not cookie_raw:
        return {}

    if isinstance(cookie_raw, dict):
        return {str(k): str(v) for k, v in cookie_raw.items()}

    raw_str = cookie_raw.strip()
    if not raw_str:
        return {}

    # Try parsing as JSON first
    if raw_str.startswith("{") and raw_str.endswith("}"):
        try:
            data = json.loads(raw_str)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            logger.debug("Failed parsing cookie string as JSON, falling back to HTTP cookie parser")

    # Parse as standard HTTP Cookie header string (e.g., "key1=val1; key2=val2")
    cookies: dict[str, str] = {}
    try:
        cookie = SimpleCookie()
        cookie.load(raw_str)
        for key, morsel in cookie.items():
            cookies[key] = morsel.value
    except Exception as e:
        logger.warning(f"SimpleCookie parsing error: {e}")

    # Fallback manual parsing if SimpleCookie missed anything
    if not cookies:
        for part in raw_str.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    cookies[k] = v

    return cookies
