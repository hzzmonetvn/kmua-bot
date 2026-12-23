import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.usage import RunUsage

from kmua.config import app_config
from kmua.plugins.agent import quota, safety, turn_tokens


@pytest.mark.asyncio
async def test_concurrent_turns_keep_separate_totals():
    async def run(tokens):
        with turn_tokens.collect():
            turn_tokens.record(RunUsage(input_tokens=tokens, output_tokens=1))
            await asyncio.sleep(0)
            return turn_tokens.footer(RunUsage(input_tokens=1, output_tokens=2))

    assert await asyncio.gather(run(10), run(20)) == [
        "Token: Input 11 · Output 3",
        "Token: Input 21 · Output 3",
    ]


def test_footer_combines_requests_and_excludes_tool_wait_from_speed(monkeypatch):
    ticks = iter([0.0, 1.0, 1.5, 3.0, 9.0, 11.0, 12.0])
    monkeypatch.setattr(turn_tokens, "monotonic", lambda: next(ticks))
    timing = turn_tokens.ResponseTiming()
    started = timing.start_request()
    timing.mark_text("   ")
    timing.mark_text("hello")
    timing.finish_request(started, 40)
    started = timing.start_request()
    timing.mark_text("later")
    timing.finish_request(started, 60)

    with turn_tokens.collect(RunUsage(requests=1, input_tokens=10)):
        turn_tokens.record(RunUsage(requests=1, output_tokens=50))
        assert turn_tokens.footer(RunUsage(requests=2, input_tokens=90, output_tokens=100), timing) == (
            "Token: Input 100 · Output 150 · 25.0 toks/s · TTFS: 0.50s · Requests: 4 · Time: 12.00s"
        )


def test_footer_without_text_or_token_usage_does_not_invent_metrics(monkeypatch):
    monkeypatch.setattr(turn_tokens, "monotonic", lambda: 0.0)
    timing = turn_tokens.ResponseTiming()
    timing.finish_request(timing.start_request(), 0)
    assert turn_tokens.footer(RunUsage(requests=1), timing) == (
        "Token: Input 0 · Output 0 · N/A toks/s · TTFS: N/A · Requests: 1 · Time: 0.00s"
    )


@pytest.mark.asyncio
async def test_unlimited_token_quota_still_records_usage(monkeypatch):
    monkeypatch.setattr(app_config, "agent_quota_free_daily_tokens", 0)
    plan = AsyncMock(side_effect=AssertionError("quota is disabled"))
    record = AsyncMock()
    monkeypatch.setattr(quota, "_plan", plan)
    monkeypatch.setattr(quota.database, "record_and_charge", record)
    # No personal account: a group allowance must not block this sender either.
    subject = quota.Subject(user_id=None, chat_id=-100123, in_group=True)

    assert await quota.can_start(subject)
    await quota.settle(subject, RunUsage(input_tokens=120_000, output_tokens=7))

    plan.assert_not_awaited()
    record.assert_awaited_once_with(
        subject.accounts(), (), quota.database.utc_day(), 120_000, 7
    )


def test_no_token_cap_with_request_or_tool_limits_enabled(monkeypatch):
    monkeypatch.setattr(app_config, "agent_usage_total_tokens_limit", 0)
    monkeypatch.setattr(app_config, "agent_usage_request_limit", 7)
    monkeypatch.setattr(app_config, "agent_usage_tool_calls_limit", 11)

    limits = safety.build_usage_limits()
    assert limits.total_tokens_limit is None
    assert limits.request_limit == 7
    assert limits.tool_calls_limit == 11
