import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic_ai.usage import RunUsage

from kmua.config import ProviderConfig, app_config
from kmua.plugins.agent import turn_tokens
from kmua.plugins.agent.tools import image, prepare
from kmua.services import image_gen


def context(user_id, *, sender_id=42, is_bot=False, sender_chat=None, guest=None, callback_user=None):
    return SimpleNamespace(deps=SimpleNamespace(
        user_id=user_id,
        chat_id=-100123,
        is_guest_mode=bool(guest),
        callback_user=callback_user,
        message=SimpleNamespace(
            id=17,
            sender_chat=sender_chat,
            from_user=SimpleNamespace(id=sender_id, is_bot=is_bot),
        ),
        client=SimpleNamespace(send_chat_action=AsyncMock(), send_photo=AsyncMock()),
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
async def test_disallowed_users_cannot_call_hidden_image_tool(monkeypatch, operation):
    monkeypatch.setattr(app_config, "owners", [1])
    monkeypatch.setattr(app_config, "agent_image_allowed_users", [42])
    monkeypatch.setattr(image_gen, "image_gen_client", object())
    generate = AsyncMock()
    edit = AsyncMock()
    monkeypatch.setattr(image, "_generate_image", generate)
    monkeypatch.setattr(image, "_edit_image", edit)

    for ctx in (
        context(9, sender_id=9),
        context(42, sender_id=9),
        context(42, is_bot=True),
        context(42, sender_chat=object()),
        context(42, guest=True),
        context(42, callback_user=SimpleNamespace(id=42, is_bot=False)),
    ):
        assert await prepare.prepare_image_tools(ctx, object()) is None
        result = await image.image_ops(ctx, operation, "draw a rooster")
        assert not result.return_value.success
    generate.assert_not_awaited()
    edit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("usage, footer", [
    ({"input_tokens": 30, "output_tokens": 90, "total_tokens": 120}, "Token: Input 130 · Output 95"),
    ({"prompt_tokens": 30, "completion_tokens": 90, "total_tokens": 120}, "Token: Input 130 · Output 95"),
    (None, "Token: Input 100 · Output 5"),
])
async def test_approved_image_generation_sends_image_and_counts_tokens(monkeypatch, usage, footer):
    monkeypatch.setattr(app_config, "owners", [1])
    monkeypatch.setattr(app_config, "agent_image_allowed_users", [42])
    monkeypatch.setattr(app_config, "agent_providers", {
        "cx": ProviderConfig(url="https://gateway.example/v1", key="test", keep_spec_as_model=True),
        "default": ProviderConfig(url="https://gateway.example/v1", key="test"),
    })
    assert image_gen._make_openai_client_args("default/another-image")["model"] == "another-image"
    monkeypatch.setattr(app_config, "agent_proxy", None)

    spec = "cx/gpt-image-2.5"
    args = image_gen._make_openai_client_args(spec)
    assert args["model"] == spec

    def respond(request):
        assert request.url.path == "/v1/images/generations"
        payload = json.loads(request.content)
        assert payload["model"] == spec
        assert payload["prompt"] == "draw a rooster"
        return httpx.Response(200, json={
            "created": 1,
            "data": [{"b64_json": base64.b64encode(b"generated image").decode()}],
            "usage": usage,
        })

    client = image_gen._ImageGenerationClient(**args)
    await client._client.close()
    async with AsyncOpenAI(
        api_key="test", base_url=args["base_url"],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as stub:
        client._client = stub
        monkeypatch.setattr(image_gen, "image_gen_client", client)
        ctx = context(42)
        tool = object()
        assert await prepare.prepare_image_tools(ctx, tool) is tool
        assert await prepare.prepare_image_tools(context(1, sender_id=1), tool) is tool
        callback = context(42, sender_id=99, is_bot=True, callback_user=SimpleNamespace(id=42, is_bot=False))
        assert await prepare.prepare_image_tools(callback, tool) is tool

        with turn_tokens.collect():
            await image.image_ops(ctx, "generate", "draw a rooster")
            assert turn_tokens.footer(RunUsage(input_tokens=100, output_tokens=5)) == footer
        ctx.deps.client.send_photo.assert_awaited_once()
        assert ctx.deps.client.send_photo.await_args.kwargs["photo"].getvalue() == b"generated image"
