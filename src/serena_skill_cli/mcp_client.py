from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError, ToolUnavailableError
from .mcp_transport import CachedMCPTransport


@dataclass(frozen=True)
class MCPSessionInfo:
    session_id: str | None
    protocol_version: str


_MAX_ERROR_FALLBACK_LENGTH = 2_000


def _error_text(data: dict[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, list):
        texts = [entry.get("text") for entry in content if isinstance(entry, dict) and entry.get("type") == "text"]
        texts = [text for text in texts if isinstance(text, str) and text]
        if texts:
            return "\n".join(texts)
    text = str(data)
    if len(text) <= _MAX_ERROR_FALLBACK_LENGTH:
        return text
    return f"{text[:_MAX_ERROR_FALLBACK_LENGTH]}..."


def _normalize_result(result: Any, *, unwrap_string_result: bool = False) -> Any:
    data = result.model_dump(by_alias=True, exclude_none=True) if hasattr(result, "model_dump") else result
    if not isinstance(data, dict):
        return data
    if data.get("isError") or data.get("is_error"):
        raise SerenaToolError(_error_text(data))
    structured = data.get("structuredContent")
    if structured is None:
        structured = data.get("structured_content")
    if structured is not None:
        if (
            unwrap_string_result
            and isinstance(structured, dict)
            and set(structured) == {"result"}
            and isinstance(structured["result"], str)
        ):
            try:
                return json.loads(structured["result"])
            except json.JSONDecodeError:
                return structured["result"]
        return structured
    content = data.get("content")
    if isinstance(content, list):
        texts = [entry.get("text") for entry in content if isinstance(entry, dict) and entry.get("type") == "text"]
        texts = [text for text in texts if isinstance(text, str)]
        if len(texts) == 1:
            text = texts[0]
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        if texts and len(texts) == len(content):
            return texts
    return data


class MCPClient:
    def __init__(self, timeout: float = 30.0, health_timeout: float = 3.0):
        self.timeout = timeout
        self.health_timeout = min(health_timeout, timeout)
        self._cached_transport = CachedMCPTransport()

    async def _legacy_session(self, url: str, operation, *, timeout: float | None = None):
        """Use the official SDK for cold/fallback calls.

        Warm calls use a cached MCP session ID and one direct local HTTP POST.
        """
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def run():
            operation_started = False
            try:
                async with (
                    streamable_http_client(url) as (read_stream, write_stream),
                    ClientSession(read_stream, write_stream) as session,
                ):
                    await session.initialize()
                    operation_started = True
                    return await operation(session)
            except (SerenaToolError, asyncio.CancelledError):
                raise
            except Exception as exc:
                if operation_started:
                    raise MCPCallError(
                        f"MCP request failed after it started for {url}: {exc}. "
                        "The tool result may be unknown; mutating calls are not retried automatically."
                    ) from exc
                raise MCPConnectionError(f"MCP connection failed for {url}: {exc}") from exc

        limit = self.timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(run(), timeout=limit)
        except TimeoutError as exc:
            raise MCPCallError(
                f"MCP operation timed out after {limit:g}s for {url}. "
                "The tool result may be unknown; mutating calls are not retried automatically."
            ) from exc

    async def initialize_session(self, url: str, *, timeout: float | None = None) -> MCPSessionInfo:
        """Create one persistent server-side MCP session without keeping a client daemon."""
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp_types.version import LATEST_HANDSHAKE_VERSION

        acquired_session_id: str | None = None
        protocol_version = LATEST_HANDSHAKE_VERSION
        limit = self.timeout if timeout is None else timeout

        async def capture_session_id(response: httpx2.Response) -> None:
            nonlocal acquired_session_id
            # SDK v2 no longer exposes a session-ID getter. Capture the HTTP
            # header even if initialize() is subsequently cancelled.
            acquired_session_id = acquired_session_id or response.headers.get("mcp-session-id")

        async def run() -> MCPSessionInfo:
            nonlocal protocol_version
            try:
                async with (
                    httpx2.AsyncClient(timeout=None, event_hooks={"response": [capture_session_id]}) as http_client,
                    streamable_http_client(url, http_client=http_client, terminate_on_close=False) as streams,
                    ClientSession(*streams) as session,
                ):
                    # Keep the stateful, pre-2026 handshake: cached requests
                    # require a negotiated MCP session, not server/discover.
                    result = await session.initialize()
                    protocol_version = result.protocol_version
                    return MCPSessionInfo(session_id=acquired_session_id, protocol_version=protocol_version)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise MCPConnectionError(f"MCP initialization failed for {url}: {exc}") from exc

        try:
            return await asyncio.wait_for(run(), timeout=limit)
        except TimeoutError as exc:
            if acquired_session_id:
                await self._cached_transport.terminate_session(
                    url,
                    acquired_session_id,
                    protocol_version,
                    timeout=min(1.0, self.health_timeout),
                )
            raise MCPConnectionError(f"MCP initialization timed out after {limit:g}s for {url}") from exc

    async def _cached_request(
        self,
        url: str,
        session_id: str,
        protocol_version: str,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return await self._cached_transport.request(
            url,
            session_id,
            protocol_version,
            method,
            params,
            timeout=self.timeout if timeout is None else timeout,
        )

    async def _collect_tools(
        self,
        url: str,
        *,
        session_id: str | None = None,
        protocol_version: str | None = None,
        timeout: float | None = None,
        details: bool = False,
    ) -> list[dict[str, Any]]:
        if session_id and protocol_version:
            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                params = {} if cursor is None else {"cursor": cursor}
                result = await self._cached_request(
                    url, session_id, protocol_version, "tools/list", params, timeout=timeout
                )
                page_tools = result.get("tools", []) if isinstance(result, dict) else []
                tools.extend(
                    (tool if details else {"name": tool["name"]})
                    for tool in page_tools if isinstance(tool, dict) and isinstance(tool.get("name"), str)
                )
                next_cursor = result.get("nextCursor") if isinstance(result, dict) else None
                if next_cursor is None:
                    return tools
                if not isinstance(next_cursor, str):
                    raise MCPCallError(f"MCP tools/list response has invalid nextCursor: {next_cursor!r}")
                if next_cursor in seen_cursors:
                    raise MCPCallError(f"MCP tools/list pagination repeated cursor: {next_cursor!r}")
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        async def op(session):
            from mcp_types import PaginatedRequestParams

            tools: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
                result = await session.list_tools(params=params)
                tools.extend(
                    tool.model_dump(mode="json", by_alias=True, exclude_none=True) if details else {"name": tool.name}
                    for tool in result.tools
                )
                next_cursor = result.next_cursor
                if next_cursor is None:
                    return tools
                if not isinstance(next_cursor, str):
                    raise MCPCallError(f"MCP tools/list response has invalid nextCursor: {next_cursor!r}")
                if next_cursor in seen_cursors:
                    raise MCPCallError(f"MCP tools/list pagination repeated cursor: {next_cursor!r}")
                seen_cursors.add(next_cursor)
                cursor = next_cursor

        return await self._legacy_session(url, op, timeout=timeout)

    async def list_tools(
        self,
        url: str,
        *,
        session_id: str | None = None,
        protocol_version: str | None = None,
        timeout: float | None = None,
    ) -> list[str]:
        tools = await self._collect_tools(
            url, session_id=session_id, protocol_version=protocol_version, timeout=timeout
        )
        return [tool["name"] for tool in tools]

    async def tool_info(
        self,
        url: str,
        name: str,
        *,
        session_id: str | None = None,
        protocol_version: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        tools = await self._collect_tools(
            url, session_id=session_id, protocol_version=protocol_version, timeout=timeout, details=True
        )
        for tool in tools:
            if tool["name"] == name:
                return tool
        raise ToolUnavailableError(f"Tool {name!r} is not advertised by the active Serena Tools server")

    async def is_ready(
        self,
        url: str,
        *,
        session_id: str | None = None,
        protocol_version: str | None = None,
        timeout: float | None = None,
    ) -> bool:
        try:
            if session_id and protocol_version:
                await self._cached_request(
                    url,
                    session_id,
                    protocol_version,
                    "tools/list",
                    {},
                    timeout=timeout or self.health_timeout,
                )
            else:
                await self._legacy_session(
                    url,
                    lambda session: session.list_tools(),
                    timeout=timeout or self.health_timeout,
                )
            return True
        except MCPSessionExpiredError:
            raise
        except (MCPConnectionError, MCPCallError, SerenaToolError):
            return False

    async def call_tool(
        self,
        url: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        session_id: str | None = None,
        protocol_version: str | None = None,
        timeout: float | None = None,
        unwrap_string_result: bool = False,
    ) -> Any:
        if session_id and protocol_version:
            result = await self._cached_request(
                url,
                session_id,
                protocol_version,
                "tools/call",
                {"name": tool, "arguments": arguments},
                timeout=timeout,
            )
            return _normalize_result(result, unwrap_string_result=unwrap_string_result)

        async def op(session):
            result = await session.call_tool(tool, arguments=arguments)
            return _normalize_result(result, unwrap_string_result=unwrap_string_result)

        return await self._legacy_session(url, op, timeout=timeout)
