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
