from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from httpx_sse import EventSource

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError


class _MissingResponse:
    pass


_MISSING = _MissingResponse()


def _jsonrpc_result(payload: Any, request_id: str) -> Any | _MissingResponse:
    if not isinstance(payload, dict):
        raise MCPCallError(f"MCP returned a non-object JSON-RPC payload: {payload!r}")
    if payload.get("id") != request_id:
        return _MISSING
    if "error" in payload:
        error = payload["error"]
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message", "MCP request failed")
            details = error.get("data")
            suffix = f" ({details})" if details is not None else ""
            raise SerenaToolError(f"MCP error {code}: {message}{suffix}")
        raise SerenaToolError(f"MCP error: {error}")
    if "result" not in payload:
        raise MCPCallError(f"MCP response has neither result nor error: {payload!r}")
    return payload["result"]


ClientFactory = Callable[..., httpx.AsyncClient]


class CachedMCPTransport:
    """Direct local HTTP transport for requests using a persisted MCP session."""

    def __init__(self, client_factory: ClientFactory | None = None):
        self._client_factory = client_factory or httpx.AsyncClient

    @staticmethod
    def _supports_url(url: str) -> bool:
        try:
            parts = urlsplit(url)
            _ = parts.port
        except ValueError:
            return False
        return parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}

    @classmethod
    def _require_supported_url(cls, url: str) -> None:
        if not cls._supports_url(url):
            raise MCPConnectionError(f"Cached-session fast path only supports local HTTP MCP URLs: {url}")

    async def terminate_session(
        self,
        url: str,
        session_id: str,
        protocol_version: str,
        *,
        timeout: float,
    ) -> None:
        """Best-effort termination for a session created by a timed-out initialize."""
        if not self._supports_url(url):
            return
        headers = {
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": protocol_version,
        }
        try:
            async with self._client_factory(timeout=timeout, trust_env=False) as client:
                await client.delete(url, headers=headers)
        except httpx.RequestError:
            pass

    async def request(
        self,
        url: str,
        session_id: str,
        protocol_version: str,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout: float,
    ) -> Any:
        self._require_supported_url(url)
        request_id = uuid.uuid4().hex
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": protocol_version,
        }

        try:
            async with (
                self._client_factory(timeout=timeout, trust_env=False) as client,
                client.stream("POST", url, content=body, headers=headers) as response,
            ):
                if response.status_code == 404:
                    await response.aread()
                    raise MCPSessionExpiredError(f"Cached MCP session expired for {url}")
                if response.status_code >= 400:
                    raw = await response.aread()
                    text = raw.decode("utf-8", errors="replace")
                    raise MCPCallError(f"MCP HTTP {response.status_code} for {url}: {text[:500]}")

                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type == "application/json":
                    raw = await response.aread()
                    try:
                        parsed = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise MCPCallError(f"Invalid JSON MCP response: {raw[:200]!r}") from exc
                    result = _jsonrpc_result(parsed, request_id)
                    if result is _MISSING:
                        raise MCPCallError("MCP JSON response did not match the request ID")
                    return result
                if content_type == "text/event-stream":
                    event_source = EventSource(response)
                    async for sse in event_source.aiter_sse():
                        if not sse.data:
                            continue
                        try:
                            parsed = json.loads(sse.data)
                        except json.JSONDecodeError as exc:
                            raise MCPCallError(f"Invalid JSON in MCP SSE response: {sse.data[:200]!r}") from exc
                        result = _jsonrpc_result(parsed, request_id)
                        if result is not _MISSING:
                            return result
                    raise MCPCallError("MCP SSE stream ended before the matching JSON-RPC response arrived")

                raw = await response.aread()
                raise MCPCallError(f"Unexpected MCP content type {content_type!r} for {url}: {raw[:200]!r}")
        except (MCPSessionExpiredError, SerenaToolError, MCPCallError):
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise MCPConnectionError(f"MCP connection failed for {url}: {exc}") from exc
        except httpx.RequestError as exc:
            raise MCPCallError(
                f"MCP request failed after it started for {url}: {exc}. "
                "The tool result may be unknown; mutating calls are not retried automatically."
            ) from exc
