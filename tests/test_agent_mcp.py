from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from waku.plugins.agent.tools.mcp import (
    MCPServerConfig,
    _PinnedTransport,
    _PublicNetworkBackend,
    build_mcp_tools,
)


def _context(user_id=5523842976):
    message = SimpleNamespace(from_user=SimpleNamespace(id=user_id, is_bot=False), sender_chat=None)
    return SimpleNamespace(deps=SimpleNamespace(
        user_id=user_id, message=message, is_guest_mode=False, callback_user=None,
    ))


def test_mcp_is_opt_in_and_rejects_unsafe_configs():
    assert build_mcp_tools({}) == []
    for url in ("http://example.com/mcp", "https://localhost/mcp", "https://127.0.0.1/mcp", "https://user:pw@example.com/mcp"):
        with pytest.raises(ValueError):
            build_mcp_tools({"docs": {"url": url, "tools": ["search"]}})
    with pytest.raises(ValueError):
        build_mcp_tools({"docs": {"url": "https://example.com/mcp", "tools": ["search", "search"]}})
    assert MCPServerConfig(url="https://example.com/mcp", tools=("search",)).audience == "owner"


@pytest.mark.asyncio
async def test_owner_mcp_tool_enforces_identity_and_fixed_arguments():
    tool = build_mcp_tools({"docs": {"url": "https://example.com/mcp", "tools": ["search"]}})[0]
    assert set(tool.function_schema.json_schema["properties"]) == {"arguments"}
    assert await tool.prepare(_context(123), SimpleNamespace()) is None
    with pytest.raises(PermissionError):
        await tool.function(_context(123), {"q": "hello"})
    owner = _context()
    assert await tool.prepare(owner, "visible") == "visible"
    client = AsyncMock()
    client.call_tool.return_value = SimpleNamespace(
        is_error=False, structured_content={"matches": ["ok"]}, content=[]
    )
    client.__aenter__.return_value = client
    with patch("waku.plugins.agent.tools.mcp.Client", return_value=client) as constructor:
        result = await tool.function(owner, {"q": "hello"})
    assert "ok" in result
    client.call_tool.assert_awaited_once_with("search", {"q": "hello"}, timeout=15)
    assert constructor.call_args.kwargs["timeout"] == 15


@pytest.mark.asyncio
async def test_mcp_transport_rejects_private_redirect_and_dns_answers():
    transport = _PinnedTransport()
    with pytest.raises(ValueError):
        await transport.handle_async_request(httpx.Request("GET", "https://127.0.0.1/mcp"))
    await transport.aclose()

    backend = _PublicNetworkBackend()
    loop = SimpleNamespace(getaddrinfo=AsyncMock(return_value=[
        (2, 1, 6, "", ("8.8.8.8", 443)),
        (2, 1, 6, "", ("127.0.0.1", 443)),
    ]))
    with patch("waku.plugins.agent.tools.mcp.asyncio.get_running_loop", return_value=loop):
        with pytest.raises(ValueError, match="public"):
            await backend.connect_tcp("example.com", 443)
