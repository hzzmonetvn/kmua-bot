"""Token totals for the model calls that produce one Telegram answer."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from pydantic_ai.usage import RunUsage


@dataclass
class TurnTokens:
    input_tokens: int = 0
    output_tokens: int = 0
    sent_content: bool = False

    def add(self, usage: RunUsage | None) -> None:
        if usage is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens

    def footer(self) -> str:
        return f"Token: Input {self.input_tokens:,} · Output {self.output_tokens:,}"


_current: ContextVar[TurnTokens | None] = ContextVar("turn_tokens", default=None)


@contextmanager
def collect(initial: RunUsage | None = None) -> Iterator[TurnTokens]:
    totals = TurnTokens()
    totals.add(initial)
    token = _current.set(totals)
    try:
        yield totals
    finally:
        _current.reset(token)


def record(usage: RunUsage | None) -> None:
    totals = _current.get()
    if totals is not None:
        totals.add(usage)


def mark_content_sent() -> None:
    totals = _current.get()
    if totals is not None:
        totals.sent_content = True


def content_was_sent() -> bool:
    totals = _current.get()
    return totals is not None and totals.sent_content


def footer(usage: RunUsage | None) -> str:
    """Combine separate calls in this turn with the main run's accumulated usage."""
    current = _current.get() or TurnTokens()
    totals = TurnTokens(current.input_tokens, current.output_tokens)
    totals.add(usage)
    return totals.footer()
