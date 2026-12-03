import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from serena_skill_cli.errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError
from serena_skill_cli.mcp_client import _MAX_ERROR_FALLBACK_LENGTH, MCPClient, _normalize_result


@dataclass
class FakeResult:
    data: dict

    def model_dump(self, **_kwargs):
        return self.data


def test_normalize_single_json_text():
    result = FakeResult({"content": [{"type": "text", "text": '{"value":1}'}], "isError": False})
    assert _normalize_result(result) == {"value": 1}


def test_normalize_single_plain_text():
    result = FakeResult({"content": [{"type": "text", "text": "OK"}]})
    assert _normalize_result(result) == "OK"


def test_normalize_empty_structured_content_is_preserved():
    result = FakeResult({"structuredContent": {}, "content": [{"type": "text", "text": "fallback"}]})
    assert _normalize_result(result) == {}


def test_normalize_error_raises_concise_tool_error():
    with pytest.raises(SerenaToolError, match="bad symbol"):
        _normalize_result(FakeResult({"isError": True, "content": [{"type": "text", "text": "bad symbol"}]}))


def test_normalize_error_truncates_unrecognized_oversized_payload():
    with pytest.raises(SerenaToolError) as error:
        _normalize_result(FakeResult({"isError": True, "diagnostics": "x" * (_MAX_ERROR_FALLBACK_LENGTH + 1)}))

    assert len(str(error.value)) == _MAX_ERROR_FALLBACK_LENGTH + 3
    assert str(error.value).endswith("...")


@pytest.fixture
def sdk_v2_types(monkeypatch):
    import sys
    import types

    @dataclass
    class PaginatedRequestParams:
        cursor: str

    module = types.ModuleType("mcp_types")
    module.PaginatedRequestParams = PaginatedRequestParams
    version = types.ModuleType("mcp_types.version")
    version.LATEST_HANDSHAKE_VERSION = "2025-11-25"
    monkeypatch.setitem(sys.modules, "mcp_types", module)
    monkeypatch.setitem(sys.modules, "mcp_types.version", version)


@pytest.fixture
def sdk_v2_http(monkeypatch):
    import sys
    import types

    class FakeHTTPClient:
        def __init__(self, *, timeout, event_hooks):
            assert timeout is None
            self.hooks = event_hooks["response"]
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            self.closed = True

        async def receive_session(self, session_id):
            for hook in self.hooks:
                await hook(SimpleNamespace(headers={"mcp-session-id": session_id}))

    module = types.ModuleType("httpx2")
    module.AsyncClient = FakeHTTPClient
    monkeypatch.setitem(sys.modules, "httpx2", module)


@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_v2_http", "sdk_v2_types")
@pytest.mark.parametrize("session_id", ["session-id", None])
async def test_initialize_session_keeps_server_session_alive(monkeypatch, session_id):
    import sys
    import types
    from contextlib import asynccontextmanager

    read_stream = object()
    write_stream = object()
    observed = {}

    @asynccontextmanager
    async def fake_streamable_http_client(url, *, http_client, terminate_on_close=True):
        observed["url"] = url
        observed["terminate_on_close"] = terminate_on_close
        if session_id is not None:
            await http_client.receive_session(session_id)
        yield read_stream, write_stream
        assert not http_client.closed

    class InitResult:
        protocol_version = "2025-06-18"

    class FakeClientSession:
        def __init__(self, read, write):
            assert read is read_stream
            assert write is write_stream

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def initialize(self):
            return InitResult()

    mcp_module = types.ModuleType("mcp")
    mcp_module.ClientSession = FakeClientSession
    mcp_client_package = types.ModuleType("mcp.client")
    streamable_module = types.ModuleType("mcp.client.streamable_http")
    streamable_module.streamable_http_client = fake_streamable_http_client
    monkeypatch.setitem(sys.modules, "mcp", mcp_module)
    monkeypatch.setitem(sys.modules, "mcp.client", mcp_client_package)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", streamable_module)

    info = await MCPClient(timeout=1).initialize_session("http://127.0.0.1:19400/mcp")

    assert info.session_id == session_id
    assert info.protocol_version == "2025-06-18"
    assert observed == {
        "url": "http://127.0.0.1:19400/mcp",
        "terminate_on_close": False,
    }


@pytest.mark.asyncio
async def test_cached_call_forwards_explicit_timeout(monkeypatch):
    client = MCPClient(timeout=2)
    observed = {}

    async def cached_request(_url, _session_id, _protocol_version, _method, _params, *, timeout=None):
        observed["timeout"] = timeout
        return {"content": [{"type": "text", "text": "[]"}], "isError": False}

    monkeypatch.setattr(client, "_cached_request", cached_request)
    result = await client.call_tool(
        "http://127.0.0.1:19400/mcp",
        "find_symbol",
        {},
        session_id="cached-session",
        protocol_version="2025-06-18",
        timeout=90.0,
    )

    assert result == []
    assert observed["timeout"] == 90.0


@pytest.mark.asyncio
async def test_is_ready_propagates_expired_cached_session(monkeypatch):
    client = MCPClient(timeout=2)

    async def expired(*_args, **_kwargs):
        raise MCPSessionExpiredError("expired")

    monkeypatch.setattr(client, "_cached_request", expired)
    with pytest.raises(MCPSessionExpiredError):
        await client.is_ready(
            "http://127.0.0.1:19400/mcp",
            session_id="expired",
            protocol_version="2025-06-18",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [MCPConnectionError, MCPCallError, SerenaToolError])
async def test_is_ready_returns_false_for_expected_mcp_failures(monkeypatch, error_type):
    client = MCPClient(timeout=2)

    async def failed(*_args, **_kwargs):
        raise error_type("expected failure")

    monkeypatch.setattr(client, "_cached_request", failed)
    assert (
        await client.is_ready(
            "http://127.0.0.1:19400/mcp",
            session_id="cached",
            protocol_version="2025-06-18",
        )
        is False
    )


@pytest.mark.asyncio
async def test_is_ready_propagates_unexpected_errors(monkeypatch):
    client = MCPClient(timeout=2)

    async def failed(*_args, **_kwargs):
        raise RuntimeError("implementation bug")

    monkeypatch.setattr(client, "_cached_request", failed)
    with pytest.raises(RuntimeError, match="implementation bug"):
        await client.is_ready(
            "http://127.0.0.1:19400/mcp",
            session_id="cached",
            protocol_version="2025-06-18",
        )


@pytest.mark.asyncio
async def test_cached_list_tools_uses_cached_request(monkeypatch):
    client = MCPClient(timeout=2)
    observed = {}

    async def cached_request(url, session_id, protocol_version, method, params, *, timeout=None):
        observed.update(
            url=url,
            session_id=session_id,
            protocol_version=protocol_version,
            method=method,
            params=params,
            timeout=timeout,
        )
        return {"tools": [{"name": "find_symbol"}, {"name": "get_symbols_overview"}]}

    monkeypatch.setattr(client, "_cached_request", cached_request)

    tools = await client.list_tools(
        "http://127.0.0.1:19400/mcp",
        session_id="cached",
        protocol_version="2025-06-18",
    )
    assert tools == ["find_symbol", "get_symbols_overview"]
    assert observed["method"] == "tools/list"
    assert observed["params"] == {}


@pytest.mark.asyncio
async def test_cached_list_tools_follows_next_cursor(monkeypatch):
    client = MCPClient(timeout=2)
    calls = []
    pages = {
        None: {"tools": [{"name": "first"}], "nextCursor": "page-2"},
        "page-2": {"tools": [{"name": "second"}], "nextCursor": "page-3"},
        "page-3": {"tools": [{"name": "third"}]},
    }

    async def cached_request(_url, _session_id, _protocol_version, _method, params, *, timeout=None):
        cursor = params.get("cursor")
        calls.append((cursor, timeout))
        return pages[cursor]

    monkeypatch.setattr(client, "_cached_request", cached_request)

    assert await client.list_tools(
        "http://127.0.0.1:19400/mcp",
        session_id="cached",
        protocol_version="2025-06-18",
    ) == ["first", "second", "third"]
    assert calls == [(None, None), ("page-2", None), ("page-3", None)]


@pytest.mark.asyncio
async def test_cached_list_tools_rejects_repeated_cursor(monkeypatch):
    client = MCPClient(timeout=2)
    calls = []

    async def cached_request(_url, _session_id, _protocol_version, _method, params, *, timeout=None):
        cursor = params.get("cursor")
        calls.append(cursor)
        return {"tools": [], "nextCursor": "same"}

    monkeypatch.setattr(client, "_cached_request", cached_request)

    with pytest.raises(MCPCallError, match="repeated cursor"):
        await client.list_tools(
            "http://127.0.0.1:19400/mcp",
            session_id="cached",
            protocol_version="2025-06-18",
        )
    assert calls == [None, "same"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_v2_types")
async def test_fallback_list_tools_follows_next_cursor(monkeypatch):
    client = MCPClient(timeout=2)
    calls = []

    @dataclass
    class Tool:
        name: str

    @dataclass
    class Page:
        tools: list[Tool]
        next_cursor: str | None = None

    pages = {
        None: Page([Tool("first")], "page-2"),
        "page-2": Page([Tool("second")]),
    }

    class FakeSession:
        async def list_tools(self, *, params=None):
            cursor = None if params is None else params.cursor
            calls.append(cursor)
            return pages[cursor]

    async def legacy_session(_url, operation, *, timeout=None):
        return await operation(FakeSession())

    monkeypatch.setattr(client, "_legacy_session", legacy_session)

    assert await client.list_tools("https://example.test/mcp") == ["first", "second"]
    assert calls == [None, "page-2"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_v2_types")
async def test_fallback_list_tools_rejects_repeated_cursor(monkeypatch):
    client = MCPClient(timeout=2)

    @dataclass
    class Page:
        tools: list
        next_cursor: str | None = "same"

    class FakeSession:
        async def list_tools(self, *, params=None):
            return Page([])

    async def legacy_session(_url, operation, *, timeout=None):
        return await operation(FakeSession())

    monkeypatch.setattr(client, "_legacy_session", legacy_session)

    with pytest.raises(MCPCallError, match="repeated cursor"):
        await client.list_tools("https://example.test/mcp")


@pytest.mark.asyncio
async def test_fallback_call_tool_does_not_list_tools_first(monkeypatch):
    import sys
    import types
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_streamable_http_client(_url):
        yield object(), object()

    class FakeClientSession:
        def __init__(self, _read, _write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, name, arguments):
            assert name == "find_symbol"
            assert arguments == {"name_path_pattern": "Foo"}
            return FakeResult({"content": [{"type": "text", "text": "[]"}]})

        async def list_tools(self):
            raise AssertionError("fallback call_tool path must not list tools explicitly")

    mcp_module = types.ModuleType("mcp")
    mcp_module.ClientSession = FakeClientSession
    mcp_client_package = types.ModuleType("mcp.client")
    streamable_module = types.ModuleType("mcp.client.streamable_http")
    streamable_module.streamable_http_client = fake_streamable_http_client
    monkeypatch.setitem(sys.modules, "mcp", mcp_module)
    monkeypatch.setitem(sys.modules, "mcp.client", mcp_client_package)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", streamable_module)

    result = await MCPClient(timeout=1).call_tool(
        "http://127.0.0.1:19400/mcp", "find_symbol", {"name_path_pattern": "Foo"}
    )
    assert result == []


@pytest.mark.asyncio
async def test_cached_request_delegates_to_transport(monkeypatch):
    client = MCPClient(timeout=1)
    observed = {}

    async def request(url, session_id, protocol_version, method, params, *, timeout):
        observed.update(
            url=url,
            session_id=session_id,
            protocol_version=protocol_version,
            method=method,
            params=params,
            timeout=timeout,
        )
        return {"ok": True}

    monkeypatch.setattr(client._cached_transport, "request", request)
    result = await client._cached_request(
        "http://127.0.0.1:19400/mcp",
        "session",
        "2025-06-18",
        "tools/list",
        {},
        timeout=0.5,
    )

    assert result == {"ok": True}
    assert observed["timeout"] == 0.5
    assert observed["method"] == "tools/list"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sdk_v2_http", "sdk_v2_types")
@pytest.mark.parametrize("timeout_after_initialize", [False, True])
async def test_initialize_timeout_terminates_acquired_session(monkeypatch, timeout_after_initialize):
    import sys
    import types
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_streamable_http_client(_url, *, http_client, terminate_on_close=True):
        assert terminate_on_close is False
        await http_client.receive_session("orphan-session")
        yield object(), object()
        if timeout_after_initialize:
            await asyncio.sleep(10)

    class FakeClientSession:
        def __init__(self, _read, _write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def initialize(self):
            if timeout_after_initialize:
                return SimpleNamespace(protocol_version="2025-06-18")
            await asyncio.sleep(10)

    mcp_module = types.ModuleType("mcp")
    mcp_module.ClientSession = FakeClientSession
    mcp_client_package = types.ModuleType("mcp.client")
    streamable_module = types.ModuleType("mcp.client.streamable_http")
    streamable_module.streamable_http_client = fake_streamable_http_client
    monkeypatch.setitem(sys.modules, "mcp", mcp_module)
    monkeypatch.setitem(sys.modules, "mcp.client", mcp_client_package)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", streamable_module)

    client = MCPClient(timeout=0.01)
    terminated = []

    async def terminate(url, session_id, protocol_version, *, timeout):
        terminated.append((url, session_id, protocol_version, timeout))

    monkeypatch.setattr(
        client._cached_transport,
        "terminate_session",
        terminate,
    )

    with pytest.raises(MCPConnectionError, match="initialization timed out"):
        await client.initialize_session("http://127.0.0.1:19400/mcp")

    expected_version = "2025-06-18" if timeout_after_initialize else "2025-11-25"
    assert terminated == [("http://127.0.0.1:19400/mcp", "orphan-session", expected_version, 0.01)]
