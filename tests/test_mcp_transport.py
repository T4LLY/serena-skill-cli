import json

import httpx
import pytest

from serena_skill_cli.errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError
from serena_skill_cli.mcp_transport import CachedMCPTransport


def make_transport(handler) -> CachedMCPTransport:
    mock_transport = httpx.MockTransport(handler)
    return CachedMCPTransport(
        client_factory=lambda **kwargs: httpx.AsyncClient(transport=mock_transport, **kwargs)
    )


@pytest.mark.asyncio
async def test_request_is_one_post_with_session_headers():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["request"] = request
        payload = json.loads(request.content)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}},
        )

    result = await make_transport(handler).request(
        "http://127.0.0.1:19400/mcp",
        "cached-session",
        "2025-06-18",
        "tools/call",
        {"name": "find_symbol", "arguments": {"name_path_pattern": "Foo"}},
        timeout=2,
    )

    request = observed["request"]
    payload = json.loads(request.content)
    assert result == {"ok": True}
    assert request.method == "POST"
    assert request.url.path == "/mcp"
    assert request.headers["Mcp-Session-Id"] == "cached-session"
    assert request.headers["MCP-Protocol-Version"] == "2025-06-18"
    assert payload["method"] == "tools/call"
    assert payload["params"] == {"name": "find_symbol", "arguments": {"name_path_pattern": "Foo"}}


@pytest.mark.asyncio
async def test_request_parses_sse_response():
    def handler(request: httpx.Request) -> httpx.Response:
        request_id = json.loads(request.content)["id"]
        payload = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            content=f"event: message\ndata: {payload}\n\n".encode(),
        )

    result = await make_transport(handler).request(
        "http://127.0.0.1:19400/mcp",
        "cached-session",
        "2025-06-18",
        "tools/list",
        {},
        timeout=2,
    )

    assert result == {"ok": True}


@pytest.mark.asyncio
async def test_404_is_explicitly_recoverable():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, headers={"content-type": "application/json"}, content=b"{}")

    with pytest.raises(MCPSessionExpiredError):
        await make_transport(handler).request(
            "http://127.0.0.1:19400/mcp",
            "expired",
            "2025-06-18",
            "tools/list",
            {},
            timeout=2,
        )


@pytest.mark.asyncio
async def test_connect_error_remains_retryable_connection_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(MCPConnectionError, match="connection failed"):
        await make_transport(handler).request(
            "http://127.0.0.1:19400/mcp",
            "cached-session",
            "2025-06-18",
            "tools/list",
            {},
            timeout=2,
        )


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ReadError("connection dropped")
        yield b""  # pragma: no cover


@pytest.mark.asyncio
async def test_read_error_remains_ambiguous_call_error():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=BrokenStream(),
        )

    with pytest.raises(MCPCallError, match="may be unknown"):
        await make_transport(handler).request(
            "http://127.0.0.1:19400/mcp",
            "cached-session",
            "2025-06-18",
            "tools/call",
            {"name": "replace_symbol_body", "arguments": {}},
            timeout=2,
        )


@pytest.mark.asyncio
async def test_terminate_session_uses_delete_with_session_header():
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed["request"] = request
        return httpx.Response(200)

    await make_transport(handler).terminate_session(
        "http://127.0.0.1:19400/mcp",
        "orphan-session",
        "2025-11-25",
        timeout=0.5,
    )

    request = observed["request"]
    assert request.method == "DELETE"
    assert request.headers["Mcp-Session-Id"] == "orphan-session"
    assert request.headers["MCP-Protocol-Version"] == "2025-11-25"


@pytest.mark.asyncio
async def test_cached_transport_rejects_nonlocal_url():
    with pytest.raises(MCPConnectionError, match="only supports local HTTP"):
        await CachedMCPTransport().request(
            "https://example.com/mcp",
            "cached-session",
            "2025-06-18",
            "tools/list",
            {},
            timeout=2,
        )
