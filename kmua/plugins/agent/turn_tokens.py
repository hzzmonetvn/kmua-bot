"""Token totals for the model calls that produce one Telegram answer."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic

from pydantic_ai.usage import RunUsage


@dataclass
class ResponseTiming:
    started: float = field(default_factory=lambda: monotonic())
    first_request: float | None = None
    first_text: float | None = None
    model_seconds: float = 0.0
    model_output_tokens: int = 0

    def start_request(self) -> float:
        now = monotonic()
        if self.first_request is None:
            self.first_request = now
        return now

    def mark_text(self, text: str) -> None:
        if self.first_text is None and text.strip():
            self.first_text = monotonic()

    def finish_request(self, started: float, output_tokens: int) -> None:
        self.model_seconds += monotonic() - started
        self.model_output_tokens += output_tokens

    def suffix(self, requests: int) -> str:
        rate = (
            f"{self.model_output_tokens / self.model_seconds:,.1f} toks/s"
            if self.model_seconds > 0 and self.model_output_tokens > 0 else "N/A toks/s"
        )
        ttfs = (
            f"{self.first_text - self.first_request:.2f}s"
            if self.first_text is not None and self.first_request is not None else "N/A"
        )
        elapsed = monotonic() - self.started
        return f" · {rate} · TTFS: {ttfs} · Requests: {requests:,} · Time: {elapsed:.2f}s"


@dataclass
class TurnTokens:
    input_tokens: int = 0
    output_tokens: int = 0
    sent_content: bool = False
    requests: int = 0

    def add(self, usage: RunUsage | None) -> None:
        if usage is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
            self.requests += usage.requests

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


def footer(usage: RunUsage | None, timing: ResponseTiming | None = None) -> str:
    """Combine separate calls in this turn with the main run's accumulated usage."""
    current = _current.get() or TurnTokens()
    totals = TurnTokens(current.input_tokens, current.output_tokens, requests=current.requests)
    totals.add(usage)
    return totals.footer() + (timing.suffix(totals.requests) if timing else "")
