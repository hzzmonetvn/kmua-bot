from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic_ai import ModelRetry

from waku.config import app_config
from waku.plugins.agent import status
from waku.plugins.agent.tools.github import (
    github_account_instructions,
    github_create_issue,
    github_list_repos,
    github_whoami,
)

OWNER_ID = 5523842976


def _deps():
    client = MagicMock()
    client.send_message = AsyncMock(return_value=SimpleNamespace(id=555))
    client.edit_message_text = AsyncMock()
    client.delete_messages = AsyncMock()
    return SimpleNamespace(
        user_id=OWNER_ID,
        chat_id=-100123,
        message=SimpleNamespace(
            id=1,
            from_user=SimpleNamespace(id=OWNER_ID, is_bot=False),
            sender_chat=None,
        ),
        client=client,
        is_guest_mode=False,
        callback_user=None,
        status_message_id=None,
        status_last_edit=0.0,
    )


def _ctx(deps=None):
    return SimpleNamespace(deps=deps or _deps())


@pytest.fixture(autouse=True)
def _owners(monkeypatch):
    monkeypatch.setattr(app_config, "owners", [OWNER_ID])


# --- status notices --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("host, expected", [("hypervm.sh", "VM"), ("ssh.instabox.sh", "Instabox")])
async def test_first_tool_sends_a_status_message(monkeypatch, host, expected):
    monkeypatch.setattr(app_config, "agent_sandbox_host", host)
    deps = _deps()

    await status.notify_tool_start(deps, "sandbox_exec", {"command": "ls -la"})

    deps.client.send_message.assert_awaited_once()
    chat_id, text = deps.client.send_message.await_args.args
    assert chat_id == deps.chat_id
    assert expected in text and "ls -la" in text
    assert deps.status_message_id == 555


@pytest.mark.asyncio
async def test_status_reuses_the_same_message_via_edit():
    deps = _deps()
    await status.notify_tool_start(deps, "sandbox_exec", {})
    deps.client.send_message.reset_mock()
    deps.status_last_edit = 0.0

    await status.notify_tool_start(deps, "websearch", {"query": "python 3.14"})

    deps.client.send_message.assert_not_awaited()
    deps.client.edit_message_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_search_query_appears_in_the_notice():
    deps = _deps()

    await status.notify_tool_start(deps, "websearch", {"query": "giá vàng hôm nay"})

    assert "giá vàng hôm nay" in deps.client.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_unknown_tool_gets_a_readable_line():
    deps = _deps()

    await status.notify_tool_start(deps, "some_new_tool", {})

    assert "some new tool" in deps.client.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_status_failure_never_raises():
    deps = _deps()
    deps.client.send_message = AsyncMock(side_effect=RuntimeError("flood wait"))

    await status.notify_tool_start(deps, "sandbox_exec", {})

    assert deps.status_message_id is None


@pytest.mark.asyncio
async def test_guest_mode_gets_no_status():
    deps = _deps()
    deps.is_guest_mode = True

    await status.notify_tool_start(deps, "sandbox_exec", {})

    deps.client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_status_deletes_the_message():
    deps = _deps()
    await status.notify_tool_start(deps, "sandbox_exec", {})

    await status.clear_status(deps)

    deps.client.delete_messages.assert_awaited_once_with(deps.chat_id, 555)
    assert deps.status_message_id is None


# --- github ----------------------------------------------------------------


@pytest.fixture
def gh_token(monkeypatch):
    monkeypatch.setattr(app_config, "agent_github_token", "ghp_test")
    monkeypatch.setattr(app_config, "agent_github_user", "sv29-bot")


def test_github_identity_comes_from_current_config_without_the_token(monkeypatch, gh_token):
    ctx = _ctx()
    instructions = github_account_instructions(ctx)
    assert "sv29-bot" in instructions
    assert "github_whoami" in instructions
    assert app_config.agent_github_token not in instructions
    monkeypatch.setattr(app_config, "agent_github_user", "replacement-bot")
    assert "replacement-bot" in github_account_instructions(ctx)
    ctx.deps.user_id = 999
    assert github_account_instructions(ctx) == ""


@pytest.mark.asyncio
async def test_github_tools_require_a_token(monkeypatch):
    monkeypatch.setattr(app_config, "agent_github_token", "")

    out = await github_whoami(_ctx())

    assert "chưa được cấu hình" in out


@pytest.mark.asyncio
async def test_github_tools_reject_non_owner(monkeypatch, gh_token):
    deps = _deps()
    deps.user_id = 999
    deps.message = SimpleNamespace(
        id=1, from_user=SimpleNamespace(id=999, is_bot=False), sender_chat=None
    )

    with pytest.raises(ModelRetry, match="Chỉ owner"):
        await github_whoami(SimpleNamespace(deps=deps))


@pytest.mark.asyncio
async def test_github_whoami_reports_the_bot_account(monkeypatch, gh_token):
    async def _req(method, path, **kwargs):
        return True, {"login": "sv29-bot", "name": "SV29", "public_repos": 3}

    monkeypatch.setattr("waku.plugins.agent.tools.github._request", _req)

    out = await github_whoami(_ctx())

    assert "sv29-bot" in out and "3" in out


@pytest.mark.asyncio
async def test_github_error_body_is_surfaced(monkeypatch, gh_token):
    async def _req(method, path, **kwargs):
        return False, 'HTTP 403 Forbidden: {"message":"Resource not accessible by integration"}'

    monkeypatch.setattr("waku.plugins.agent.tools.github._request", _req)

    out = await github_list_repos(_ctx())

    assert "403" in out
    assert "Resource not accessible" in out


@pytest.mark.asyncio
async def test_github_create_issue_rejects_empty_title(monkeypatch, gh_token):
    out = await github_create_issue(_ctx(), "owner/repo", "   ")

    assert "không được để trống" in out


@pytest.mark.asyncio
async def test_github_create_issue_returns_the_url(monkeypatch, gh_token):
    async def _req(method, path, **kwargs):
        assert method == "POST"
        return True, {"number": 7, "html_url": "https://github.com/o/r/issues/7"}

    monkeypatch.setattr("waku.plugins.agent.tools.github._request", _req)

    out = await github_create_issue(_ctx(), "o/r", "Bug", "details")

    assert "#7" in out and "issues/7" in out
