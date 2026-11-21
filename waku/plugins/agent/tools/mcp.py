"""Opt-in MCP tools with fixed server and tool allowlists."""

import asyncio
import ipaddress
import json
import re
import socket
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import httpcore
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_ai import RunContext, Tool
from pydantic_ai.tools import ToolDefinition

from waku.plugins.agent import datatype

_TIMEOUT = 15
_MAX_RESULT_LENGTH = 4000
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\Z")


class MCPServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    tools: tuple[str, ...] = Field(min_length=1)
    audience: Literal["owner", "public"] = "owner"

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.query
        ):
            raise ValueError("MCP server URL must be a remote HTTPS URL without credentials or query")
        try:
            parsed.port
            parsed.hostname.encode("ascii")
        except (ValueError, UnicodeError) as exc:
            raise ValueError("Invalid MCP server hostname or port") from exc
        if parsed.hostname.lower().rstrip(".").endswith((".localhost", ".local", ".internal")):
            raise ValueError("Local MCP server hostnames are not allowed")
        if parsed.hostname.lower().rstrip(".") in {"localhost", "local", "internal"}:
            raise ValueError("Local MCP server hostnames are not allowed")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            pass
        else:
            if not address.is_global:
                raise ValueError("MCP server address must be public")
        return value

    @field_validator("tools")
    @classmethod
    def validate_tools(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values) or not all(_NAME.fullmatch(name) for name in values):
            raise ValueError("MCP tool names must be unique, nonempty identifiers")
        return values


class _PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except socket.gaierror as exc:
            raise ValueError("MCP server address could not be resolved") from exc
        addresses = [str(ipaddress.ip_address(item[4][0])) for item in infos]
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            raise ValueError("MCP server address must resolve only to public IPs")
        return await self._backend.connect_tcp(addresses[0], port, **kwargs)

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise PermissionError("MCP Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, response: httpcore.Response) -> None:
        self._response = response

    async def __aiter__(self):
        async for chunk in self._response.stream:
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class _PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._pool = httpcore.AsyncConnectionPool(network_backend=_PublicNetworkBackend())

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https" or request.url.host is None:
            raise ValueError("MCP transport requires HTTPS")
        host = request.url.host.lower().rstrip(".")
        if host in {"localhost", "local", "internal"} or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("Local MCP endpoints are not allowed")
        if request.url.username or request.url.password:
            raise ValueError("MCP URL credentials are not allowed")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not address.is_global:
                raise ValueError("Private MCP endpoints are not allowed")
        core_request = httpcore.Request(
            request.method,
            str(request.url),
            headers=request.headers.raw,
            content=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.host},
        )
        response = await self._pool.handle_async_request(core_request)
        return httpx.Response(
            response.status, headers=response.headers, stream=_ResponseStream(response),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def _http_client(**kwargs: Any) -> httpx.AsyncClient:
    kwargs.pop("transport", None)
    kwargs["transport"] = _PinnedTransport()
    kwargs["follow_redirects"] = False
    kwargs["trust_env"] = False
    kwargs["timeout"] = httpx.Timeout(_TIMEOUT)
    return httpx.AsyncClient(**kwargs)


def _configured_tool(url: str, remote_name: str, audience: str, tool_name: str) -> Tool:
    def allowed(ctx: RunContext[datatype.ContextDeps]) -> bool:
        if ctx.deps.is_guest_mode or ctx.deps.message is None:
            return False
        if audience == "owner":
            from .control import _verified_owner

            return _verified_owner(ctx)
        return True

    async def prepare(
        ctx: RunContext[datatype.ContextDeps], definition: ToolDefinition
    ) -> ToolDefinition | None:
        return definition if allowed(ctx) else None

    async def call(ctx: RunContext[datatype.ContextDeps], arguments: dict[str, Any]) -> str:
        if not allowed(ctx):
            raise PermissionError("MCP tool access denied")
        async with asyncio.timeout(_TIMEOUT):
            transport = StreamableHttpTransport(url, httpx_client_factory=_http_client)
            async with Client(transport, timeout=_TIMEOUT) as client:
                response = await client.call_tool(remote_name, arguments, timeout=_TIMEOUT)
        if response.is_error:
            return "MCP tool failed."
        if response.structured_content is not None:
            output = json.dumps(response.structured_content, ensure_ascii=False, default=str)
        else:
            output = "\n".join(block.text for block in response.content if block.type == "text")
        return output[:_MAX_RESULT_LENGTH]

    return Tool(call, name=tool_name, description=f"Call the configured MCP tool {tool_name}.", prepare=prepare)


def build_mcp_tools(servers: Mapping[str, MCPServerConfig | Mapping[str, Any]]) -> list[Tool]:
    """Build one fixed tool per explicitly configured server/tool pair; empty means disabled."""
    result: list[Tool] = []
    names: set[str] = set()
    for alias, raw_config in servers.items():
        if not _NAME.fullmatch(alias):
            raise ValueError(f"Invalid MCP server alias: {alias!r}")
        config = MCPServerConfig.model_validate(raw_config)
        for remote_name in config.tools:
            tool_name = f"mcp_{alias}_{remote_name}"
            if tool_name in names:
                raise ValueError(f"Duplicate MCP tool name: {tool_name}")
            names.add(tool_name)

            result.append(_configured_tool(config.url, remote_name, config.audience, tool_name))
    return result


__all__ = ["MCPServerConfig", "build_mcp_tools"]
