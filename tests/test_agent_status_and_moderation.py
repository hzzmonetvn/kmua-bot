import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram import raw
from pyrogram.file_id import FileId

from kmua.plugins.agent import datatype, status, tools
from kmua.plugins.agent.tools import prepare


def _deps(chat_id=-100123, guest=False):
    message = MagicMock()
    message.id = 10
    message.guest_query_id = "q" if guest else None
    deps = datatype.ContextDeps(
        client=MagicMock(send_message=AsyncMock(), edit_message_text=AsyncMock()),
        user_id=1,
        chat_id=chat_id,
        message=message,
    )
    return deps


@pytest.fixture
def clawdee(monkeypatch):
    monkeypatch.setattr(status, "_pack_cache", None)
    monkeypatch.setattr(status, "_reaction_history", status.OrderedDict())
    return raw.types.messages.StickerSet(
        set=None,
        documents=[raw.types.Document(
            id=id_, dc_id=2, access_hash=9, file_reference=b"ref", date=0,
            mime_type="image/webp", size=1, attributes=[],
        ) for id_ in (10, 20, 30)],
        packs=[raw.types.StickerPack(emoticon="😊", documents=[10]),
               raw.types.StickerPack(emoticon="😢", documents=[20])],
        keywords=[],
    )


@pytest.mark.parametrize("text", ["cảm ơn", "một câu bình thường"])
def test_clawdee_rotates_through_every_sticker(clawdee, text):
    def pick(chat_id):
        return FileId.decode(status._reaction_file_id(clawdee, text, chat_id)).media_id

    cycle = [pick(123), pick(123), pick(123)]
    assert set(cycle) == {10, 20, 30}
    if text == "cảm ơn":
        assert cycle[0] == pick(456) == pick(123) == 10
    else:
        assert pick(123) in cycle


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "media_id"), [("cảm ơn", 10), ("buồn quá", 20)])
async def test_clawdee_mood_and_stop_button(clawdee, text, media_id):
    deps = _deps()
    deps.stop_turn_token = "a" * 24
    deps.message.text = text
    deps.message.reply_sticker = AsyncMock(return_value=SimpleNamespace(id=99))
    deps.client.edit_message_reply_markup = AsyncMock()
    deps.client.invoke = AsyncMock(return_value=clawdee)

    await status.show_turn_start(deps)

    assert deps.client.invoke.await_args.args[0].stickerset.short_name == "Clawdee"
    deps.message.reply_sticker.assert_awaited_once()
    args, kwargs = deps.message.reply_sticker.await_args
    assert FileId.decode(args[0]).media_id == media_id
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == f"agent_stop:{deps.stop_turn_token}"
    await status.clear_status(deps)
    deps.client.edit_message_reply_markup.assert_awaited_once()
    args, kwargs = deps.client.edit_message_reply_markup.await_args
    assert args == (deps.chat_id, 99)
    assert kwargs["reply_markup"].inline_keyboard == []
    deps.client.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("guest", [False, True])
async def test_unavailable_pack_or_guest_never_posts_text(monkeypatch, guest):
    monkeypatch.setattr(status, "_pack_cache", None)
    deps = _deps(guest=guest)
    deps.client.invoke = AsyncMock(side_effect=TimeoutError)
    deps.message.reply_sticker = AsyncMock()
    await status.show_turn_start(deps)
    assert deps.status_message_id is None
    assert deps.client.invoke.await_count == (0 if guest else 1)
    deps.message.reply_sticker.assert_not_awaited()
    deps.client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_callback_only_accepts_the_requesting_user():
    task = MagicMock()
    task.done.return_value = False
    token, turn = status.track_turn(-100123, 42, task)
    try:
        other = SimpleNamespace(
            data=f"agent_stop:{token}",
            from_user=SimpleNamespace(id=43, is_bot=False),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123)),
            answer=AsyncMock(),
        )
        await status.stop_turn_callback(None, other)
        task.cancel.assert_not_called()
        assert turn.stop_requested is False

        owner = SimpleNamespace(
            data=f"agent_stop:{token}",
            from_user=SimpleNamespace(id=42, is_bot=False),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123)),
            answer=AsyncMock(),
        )
        await status.stop_turn_callback(None, owner)
        task.cancel.assert_called_once()
        assert turn.stop_requested is True
    finally:
        status.active_turns.pop(token, None)


@pytest.mark.asyncio
async def test_moderation_tools_are_gated_per_group(monkeypatch):
    tool_def = object()

    private_deps = _deps(chat_id=1234)
    ctx_private = SimpleNamespace(deps=private_deps)
    assert (
        await prepare.prepare_group_moderation_tools(ctx_private, tool_def) is None
    )

    group_deps = _deps(chat_id=-100123)
    ctx_group = SimpleNamespace(deps=group_deps)

    async def config_for(enabled):
        return SimpleNamespace(agent_group_manage_enabled=enabled)

    async def disabled(_cid):
        return await config_for(False)

    async def enabled(_cid):
        return await config_for(True)

    monkeypatch.setattr(prepare.database, "get_chat_config", disabled)
    assert await prepare.prepare_group_moderation_tools(ctx_group, tool_def) is None

    monkeypatch.setattr(prepare.database, "get_chat_config", enabled)
    assert (
        await prepare.prepare_group_moderation_tools(ctx_group, tool_def) is tool_def
    )


def test_moderation_functions_exist_for_registration():
    for name in (
        "ban_user",
        "mute_user",
        "promote_user",
        "lock_chat",
        "set_chat_title",
        "get_group_member_info",
    ):
        assert callable(getattr(tools, name))


def test_provider_keeps_prefixed_spec_when_flagged(monkeypatch):
    """A gateway that routes by 'cx/model' must receive the spec verbatim."""
    from kmua.plugins.agent import provider

    calls = {}

    class FakeModel:
        def __init__(self, model_name=None, provider=None, **kw):
            calls["model_name"] = model_name

    monkeypatch.setattr(provider, "VideoCapableOpenAIChatModel", FakeModel)
    monkeypatch.setattr(provider, "_make_openai_provider", lambda _n: object())
    monkeypatch.setattr(
        provider,
        "_get_provider",
        lambda _n: SimpleNamespace(type="chat_completions", keep_spec_as_model=True),
    )
    provider.make_chat_model("cx/codex-auto-review")
    assert calls["model_name"] == "cx/codex-auto-review"

    monkeypatch.setattr(
        provider,
        "_get_provider",
        lambda _n: SimpleNamespace(type="chat_completions", keep_spec_as_model=False),
    )
    provider.make_chat_model("cx/codex-auto-review")
    assert calls["model_name"] == "codex-auto-review"
