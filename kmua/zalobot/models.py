from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ZaloContextDeps:
    mid: str | int | None
    author_id: str
    thread_id: str
    thread_type: Any
    message_object: Any
    client: Any
