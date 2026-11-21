import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic_ai import ModelRetry, UsageLimits
from pydantic_ai.exceptions import UsageLimitExceeded

from waku.config import app_config
from waku.plugins.agent import runner
from waku.plugins.agent.tools.control import (
    change_chat_model,
    request_bot_restart,
    sender_identity_instructions,
)
from waku.plugins.agent.tools.image import edit_image, generate_image
from waku.plugins.agent.tools.prepare import (
    prepare_image_edit_tools,
    prepare_image_gen_tools,
    prepare_owner_control_tools,
    prepare_video_gen_tools,
)
from waku.plugins.agent.tools.web import webfetch


OWNER_ID = 5523842976


def _ctx(user_id=OWNER_ID, *, sender_chat=None, sender_id=None):
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=user_id if sender_id is None else sender_id, is_bot=False),
        sender_chat=sender_chat,
    )
    return SimpleNamespace(deps=SimpleNamespace(
        user_id=user_id, message=message, chat_id=-100123, client=MagicMock(),
        is_guest_mode=False, callback_user=None,
    ))


@pytest.mark.asyncio
async def test_owner_model_control_checks_real_sender_and_provider():
    with patch.object(runner, "get_chat_model_override", AsyncMock(return_value=None)) as get_override, \
         patch.object(runner, "set_chat_model_override", AsyncMock()) as set_override:
        assert "mặc định" in await change_chat_model(_ctx())
        get_override.assert_awaited_once_with(-100123, "main")
        assert "không hợp lệ" in await change_chat_model(_ctx(), "missing/model")
        set_override.assert_not_awaited()
        assert "Đã chọn" in await change_chat_model(_ctx(), "default/example", "small")
        set_override.assert_awaited_once_with(-100123, "default/example", "small")
        assert "mặc định" in await change_chat_model(_ctx(), "default", "small")
        set_override.assert_awaited_with(-100123, None, "small")

        for ctx in (_ctx(123), _ctx(sender_id=123), _ctx(sender_chat=SimpleNamespace(id=-100))):
            set_override.reset_mock()
            assert await prepare_owner_control_tools(ctx, "tool") is None
            assert "Chỉ owner" in await change_chat_model(ctx, "default/example")
            set_override.assert_not_awaited()

        callback_ctx = _ctx()
        callback_ctx.deps.message.from_user = SimpleNamespace(id=999, is_bot=True)
        callback_ctx.deps.callback_user = SimpleNamespace(id=OWNER_ID, is_bot=False)
        assert await prepare_owner_control_tools(callback_ctx, "tool") == "tool"
        assert "Đã chọn" in await change_chat_model(callback_ctx, "default/example")
        callback_ctx.deps.callback_user = SimpleNamespace(id=123, is_bot=False)
        assert await prepare_owner_control_tools(callback_ctx, "tool") is None


def test_sender_identity_instructions_follow_verified_owner():
    owner_text = sender_identity_instructions(_ctx())
    assert "is the bot owner" in owner_text and str(OWNER_ID) in owner_text
    for ctx in (_ctx(123), _ctx(sender_id=123), _ctx(sender_chat=SimpleNamespace(id=-100))):
        text = sender_identity_instructions(ctx)
        assert "NOT the bot owner" in text and str(OWNER_ID) not in text
    callback_ctx = _ctx()
    callback_ctx.deps.message.from_user = SimpleNamespace(id=999, is_bot=True)
    callback_ctx.deps.callback_user = SimpleNamespace(id=OWNER_ID, is_bot=False)
    assert "is the bot owner" in sender_identity_instructions(callback_ctx)


@pytest.mark.asyncio
async def test_restart_tool_only_sends_owner_confirmation():
    with patch("waku.plugins.reload.request_owner_restart", AsyncMock()) as request:
        for ctx in (_ctx(123), _ctx(sender_id=123), _ctx(sender_chat=SimpleNamespace(id=-100))):
            assert "Chỉ owner" in await request_bot_restart(ctx)
        request.assert_not_awaited()
        assert "xác nhận" in await request_bot_restart(_ctx())
        request.assert_awaited_once()
        assert request.await_args.args[1] == OWNER_ID

    with patch("waku.plugins.reload.request_owner_restart", AsyncMock(side_effect=RuntimeError("unsupervised"))):
        assert "supervisor" in await request_bot_restart(_ctx())


@pytest.mark.asyncio
async def test_omniroute_media_tools_hidden_and_blocked_for_nonowners(monkeypatch):
    monkeypatch.setattr(app_config, "agent_omniroute_api_url", "https://api.test.example")
    with patch("waku.plugins.agent.tools.prepare.image_gen.image_gen_client", None), \
         patch("waku.plugins.agent.tools.image.aiohttp.ClientSession") as session:
        for ctx in (_ctx(123), _ctx(sender_id=123), _ctx(sender_chat=SimpleNamespace(id=-100))):
            assert await prepare_image_gen_tools(ctx, "tool") is None
            assert await prepare_video_gen_tools(ctx, "tool") is None
            ctx.deps.message.id = 123
            ctx.deps.client.send_chat_action = AsyncMock()
            with pytest.raises(ModelRetry, match="Only the bot owner"):
                await generate_image(ctx, "a cat")
            ctx.deps.client.send_chat_action.assert_not_awaited()
        session.assert_not_called()


@pytest.mark.asyncio
async def test_configured_omniroute_image_clients_restrict_generation_and_edit(monkeypatch):
    monkeypatch.setattr(app_config, "agent_image_gen_model", "default/image")
    monkeypatch.setattr(app_config, "agent_image_edit_model", "default/edit")
    with patch.object(app_config.agent_providers["default"], "url", "https://api.hzzmonet.io.vn/v1"), \
         patch("waku.plugins.agent.tools.prepare.image_gen.image_gen_client", MagicMock()), \
         patch("waku.plugins.agent.tools.prepare.image_gen.image_edit_client", MagicMock()):
        ctx = _ctx(123)
        ctx.deps.client.send_chat_action = AsyncMock()
        assert await prepare_image_gen_tools(ctx, "tool") is None
        assert await prepare_image_edit_tools(ctx, "tool") is None
        with pytest.raises(ModelRetry, match="Only the bot owner"):
            await generate_image(ctx, "a cat")
        ctx.deps.client.send_chat_action.assert_not_awaited()
        with pytest.raises(ModelRetry, match="Only the bot owner"):
            await edit_image(ctx, "make it blue")


@pytest.mark.asyncio
async def test_webfetch_rejects_nonowner_without_crawling():
    with patch("waku.plugins.agent.tools.web._fetch_http", AsyncMock()) as fetch:
        with pytest.raises(ModelRetry, match="Only the bot owner"):
            await webfetch(_ctx(123), "https://api.hzzmonet.io.vn/api/models")
        fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_both_agent_branches_apply_same_usage_limits(monkeypatch, streaming):
    class EmptyRun:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def __aiter__(self):
            if False:
                yield None

        def all_messages(self):
            return []

    agent = MagicMock()
    agent.iter.return_value = EmptyRun()
    message = SimpleNamespace(chat=None, reply_text=AsyncMock())
    deps = SimpleNamespace(is_guest_mode=False)
    monkeypatch.setattr(app_config, "agent_streaming", streaming)
    monkeypatch.setattr(app_config, "agent_request_limit", 2)
    monkeypatch.setattr(app_config, "agent_tool_calls_limit", 3)
    monkeypatch.setattr(app_config, "agent_total_tokens_limit", 400)
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _chat: True)
    typing = AsyncMock()
    monkeypatch.setattr(runner, "TypingKeepAlive", lambda *_args: typing)
    output = MagicMock()
    output.show_thinking_preview = AsyncMock()
    monkeypatch.setattr(runner, "StreamingOutput", lambda *_args, **_kwargs: output)

    await runner._run_agent_impl(
        agent, MagicMock(), message, 123, -100123, ["hello"], [], deps,
        None, "model", "vi-VN",
    )
    limits = agent.iter.call_args.kwargs["usage_limits"]
    assert isinstance(limits, UsageLimits)
    assert (limits.request_limit, limits.tool_calls_limit, limits.total_tokens_limit) == (2, 3, 400)
    assert message.reply_text.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_usage_limit_notifies_user_without_saving_history(monkeypatch, streaming):
    class LimitRun:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise UsageLimitExceeded("limit reached")

    agent = MagicMock()
    agent.iter.return_value = LimitRun()
    message = SimpleNamespace(chat=None, reply_text=AsyncMock())
    monkeypatch.setattr(app_config, "agent_streaming", streaming)
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _chat: True)
    monkeypatch.setattr(runner, "TypingKeepAlive", lambda *_args: AsyncMock())
    output = MagicMock()
    output.show_thinking_preview = AsyncMock()
    output.abort = AsyncMock()
    monkeypatch.setattr(runner, "StreamingOutput", lambda *_args, **_kwargs: output)
    with patch.object(runner.memttlcache, "set", AsyncMock()) as save:
        await runner._run_agent_impl(
            agent, MagicMock(), message, 123, -100123, ["hello"], [],
            SimpleNamespace(is_guest_mode=False), None, "model", "vi-VN",
        )
    assert "giới hạn" in message.reply_text.await_args.args[0]
    save.assert_not_awaited()
    if streaming:
        output.abort.assert_awaited_once()


@pytest.mark.asyncio
async def test_cooldown_atomically_blocks_overlapping_turns(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def hold_turn(**_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(runner, "_run_agent_impl", hold_turn)
    monkeypatch.setattr(app_config, "agent_user_cooldown_seconds", 3)
    message = SimpleNamespace(reply_text=AsyncMock())
    kwargs = dict(
        agi=None, client=MagicMock(), message=message, user_id=OWNER_ID,
        chat_id=-10055555, user_prompt=[], history=[],
        deps=SimpleNamespace(is_guest_mode=False), multimodal_model=None,
        model=None, lang="vi-VN",
    )
    first = asyncio.create_task(runner.run_agent(**kwargs))
    try:
        await started.wait()
        await runner.run_agent(**kwargs)
        assert calls == 1
        message.reply_text.assert_awaited_once()
        assert "quá nhanh" in message.reply_text.await_args.args[0]
    finally:
        release.set()
        await first
        await runner.memttlcache.delete(f"agent_turn_cooldown:{kwargs['chat_id']}:{OWNER_ID}")


def test_make_chat_model_default_fallback():
    from waku.plugins.agent import provider
    with patch.object(provider, "_get_provider") as get_p, \
         patch.object(provider, "_make_openai_provider") as make_p, \
         patch.object(provider, "VideoCapableOpenAIChatModel") as model_cls:
        get_p.return_value = SimpleNamespace(type="chat_completions", url="http://test", key="k")
        make_p.return_value = MagicMock()
        model_cls.return_value = MagicMock()

        for spec in ("default", "reset", "clear", "none", "", None):
            res = provider.make_chat_model(spec)
            assert res is not None
            # Verified it extracted the global agent_model instead of literal "default"
            _, parsed_model = provider._parse_spec(app_config.agent_model)
            assert model_cls.call_args.kwargs["model_name"] == parsed_model


@pytest.mark.asyncio
async def test_change_chat_model_reset_keywords():
    with patch.object(runner, "set_chat_model_override", AsyncMock()) as set_override:
        for kw in ("default", "reset", "clear", "none"):
            res = await change_chat_model(_ctx(), kw, "main")
            assert "mặc định" in res
            set_override.assert_awaited_with(-100123, None, "main")


@pytest.mark.asyncio
async def test_runner_safely_recovers_from_corrupt_model_overrides(monkeypatch):
    class DummyRun:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_args):
            pass
        def __aiter__(self):
            return self
        async def __anext__(self):
            raise StopAsyncIteration

    agent = MagicMock()
    agent.iter.return_value = DummyRun()
    message = SimpleNamespace(chat=None, reply_text=AsyncMock())
    monkeypatch.setattr(runner, "is_chat_allowed", lambda _chat: True)
    monkeypatch.setattr(runner, "TypingKeepAlive", lambda *_args: AsyncMock())
    output = MagicMock()
    output.show_thinking_preview = AsyncMock()
    output.finish = AsyncMock()
    monkeypatch.setattr(runner, "StreamingOutput", lambda *_args, **_kwargs: output)

    # Test with "default" override as well as invalid provider override
    for corrupt_override in ("default", "missing_provider/some_model"):
        with patch.object(runner, "get_chat_model_override", AsyncMock(side_effect=lambda chat_id, role: corrupt_override if role == "main" else None)), \
             patch.object(runner, "set_chat_model_override", AsyncMock()) as set_override:
            fallback_model = MagicMock()
            await runner._run_agent_impl(
                agent, MagicMock(), message, 123, -100123, ["hello"], [],
                SimpleNamespace(is_guest_mode=False), None, fallback_model, "vi-VN",
            )
            # The corrupt override was safely cleared
            set_override.assert_awaited_with(-100123, None, "main")
            # And agent ran using fallback_model instead of crashing
            assert agent.iter.call_args.kwargs["model"] == fallback_model


def test_followup_safely_recovers_from_corrupt_small_model_override():
    from waku.plugins.agent.followup import _default_relevance_check_agent, _make_relevance_check_agent

    # "default", "reset", or non-existent provider should not crash and fall back to default agent
    for corrupt_spec in ("default", "reset", "clear", "none", "nonexistent_provider/some_model"):
        agent = _make_relevance_check_agent(corrupt_spec)
        assert agent == _default_relevance_check_agent


@pytest.mark.asyncio
async def test_set_model_command_reset_and_validation(monkeypatch):
    from waku.plugins.agent import agent as agent_module

    db_user = SimpleNamespace(is_bot_global_admin=True)
    monkeypatch.setattr("waku.database.get_user_by_id", AsyncMock(return_value=db_user))
    monkeypatch.setattr("waku.plugins.agent.agent.is_chat_allowed", lambda _id: True)

    client = MagicMock()
    client.get_chat = AsyncMock(return_value=SimpleNamespace(title="Target Group"))

    # 1. Test /model default resets all models
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER_ID),
        chat=SimpleNamespace(id=-100123),
        text="/model default",
        reply_text=AsyncMock(),
    )
    with patch("waku.plugins.agent.agent.set_chat_model_override", AsyncMock()) as set_override:
        await agent_module.set_model_command(client, msg)
        assert set_override.await_count == 3
        set_override.assert_any_await(-100123, None, "main")
        set_override.assert_any_await(-100123, None, "multimodal")
        set_override.assert_any_await(-100123, None, "small")
        assert "mặc định" in msg.reply_text.await_args.args[0]

    # 2. Test /model -1003989834547 default parses target chat ID without '@'
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER_ID),
        chat=SimpleNamespace(id=-100123),
        text="/model -1003989834547 default",
        reply_text=AsyncMock(),
    )
    with patch("waku.plugins.agent.agent.set_chat_model_override", AsyncMock()) as set_override:
        await agent_module.set_model_command(client, msg)
        set_override.assert_any_await(-1003989834547, None, "main")

    # 3. Test /model invalid_provider/model rejects and gives hint
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER_ID),
        chat=SimpleNamespace(id=-100123),
        text="/model el/deepseek-v4.1-flash-uncensored",
        reply_text=AsyncMock(),
    )
    with patch("waku.plugins.agent.agent.set_chat_model_override", AsyncMock()) as set_override:
        await agent_module.set_model_command(client, msg)
        set_override.assert_not_awaited()
        reply_text = msg.reply_text.await_args.args[0]
        assert "chưa được cấu hình" in reply_text
        assert "default/el/deepseek-v4.1-flash-uncensored" in reply_text

    # 4. Test /model default/valid_model succeeds
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=OWNER_ID),
        chat=SimpleNamespace(id=-100123),
        text="/model default/auto/best-vision",
        reply_text=AsyncMock(),
    )
    with patch("waku.plugins.agent.agent.set_chat_model_override", AsyncMock()) as set_override:
        await agent_module.set_model_command(client, msg)
        set_override.assert_any_await(-100123, "default/auto/best-vision", "main")
        set_override.assert_any_await(-100123, "default/auto/best-vision", "multimodal")


