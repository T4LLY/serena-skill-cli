from pathlib import Path

import pytest
from service_test_support import FakeClient, cached_state

import serena_skill_cli.server_manager as server_manager_module
import serena_skill_cli.service as service_module
from serena_skill_cli.errors import MCPCallError
from serena_skill_cli.service import SerenaService
from serena_skill_cli.state import ServerState


@pytest.mark.asyncio
async def test_tool_call_fast_path_uses_cached_session_without_readiness_or_initialize(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient()
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    result = await service.call_tool("find_symbol", {"name_path_pattern": "Foo"})

    assert result["tool"] == "find_symbol"
    assert service.client.ready_calls == 0
    assert service.client.initialize_calls == 0
    assert service.client.tool_calls == 1
    assert service.client.last_session == ("session-old", "2025-06-18")


@pytest.mark.asyncio
async def test_mutating_call_default_is_not_retried_after_ambiguous_failure(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-edit"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project, pid=321)
    state = ServerState(**{**state.__dict__, "port": 19401, "url": "http://127.0.0.1:19401/mcp"})
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 321)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-321" if pid == 321 else None)

    class AmbiguousClient(FakeClient):
        async def call_tool(self, _url, _tool, _arguments, **_kwargs):
            self.tool_calls += 1
            raise MCPCallError("response lost")

    client = AmbiguousClient()
    service.client = client

    with pytest.raises(MCPCallError, match="response lost"):
        await service.call_tool("insert_after_symbol", {"body": "x"})

    assert client.tool_calls == 1
    assert client.ready_calls == 0
    assert client.initialize_calls == 0


@pytest.mark.asyncio
async def test_read_call_can_opt_in_to_retry_after_ambiguous_failure(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-read-retry"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19400)

    class AmbiguousReadClient(FakeClient):
        async def call_tool(self, _url, tool, arguments, **kwargs):
            self.tool_calls += 1
            if self.tool_calls == 1:
                raise MCPCallError("response lost")
            self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
            return {"tool": tool, "arguments": arguments}

    client = AmbiguousReadClient()
    service.client = client

    result = await service.call_tool("find_symbol", {"name_path_pattern": "Foo"}, retry_safe=True)

    assert result["tool"] == "find_symbol"
    assert client.tool_calls == 2


@pytest.mark.asyncio
async def test_list_tools_retries_ambiguous_read_failure_on_live_server(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-list-retry"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19400)

    class AmbiguousListClient(FakeClient):
        async def list_tools(self, _url, **kwargs):
            self.list_calls += 1
            if self.list_calls == 1:
                raise MCPCallError("response lost")
            self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
            return ["find_symbol"]

    client = AmbiguousListClient()
    service.client = client

    assert await service.list_tools() == ["find_symbol"]
    assert client.list_calls == 2


@pytest.mark.asyncio
async def test_list_tools_uses_cached_session(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    project.mkdir()
    service = SerenaService(project)
    client = FakeClient()
    service.client = client
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    assert await service.list_tools() == ["find_symbol"]
    assert client.list_calls == 1
    assert client.initialize_calls == 0
    assert client.last_session == ("session-old", "2025-06-18")


@pytest.mark.asyncio
async def test_recent_server_tool_call_uses_remaining_startup_timeout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-startup-timeout"
    project.mkdir()
    service = SerenaService(project, timeout=30.0, startup_timeout=120.0)
    client = FakeClient()
    service.client = client
    state = cached_state(project)
    state = ServerState(**{**state.__dict__, "started_at": 990.0})
    state.save(service.paths.state_file)
    monkeypatch.setattr(service_module.time, "time", lambda: 1000.0)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    await service.call_tool("find_symbol", {"name_path_pattern": "Foo"})

    assert client.last_timeout == pytest.approx(110.0)


@pytest.mark.asyncio
async def test_warm_server_tool_call_uses_normal_operation_timeout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-warm-timeout"
    project.mkdir()
    service = SerenaService(project, timeout=30.0, startup_timeout=120.0)
    client = FakeClient()
    service.client = client
    state = cached_state(project)
    state = ServerState(**{**state.__dict__, "started_at": 800.0})
    state.save(service.paths.state_file)
    monkeypatch.setattr(service_module.time, "time", lambda: 1000.0)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    await service.call_tool("find_symbol", {"name_path_pattern": "Foo"})

    assert client.last_timeout == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_recent_server_list_tools_uses_remaining_startup_timeout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-list-startup-timeout"
    project.mkdir()
    service = SerenaService(project, timeout=30.0, startup_timeout=120.0)
    client = FakeClient()
    service.client = client
    state = ServerState(**{**cached_state(project).__dict__, "started_at": 990.0})
    state.save(service.paths.state_file)
    monkeypatch.setattr(service_module.time, "time", lambda: 1000.0)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    await service.list_tools()

    assert client.last_timeout == pytest.approx(110.0)


@pytest.mark.asyncio
async def test_wrapped_lsp_call_keeps_one_http_tool_call_when_backend_is_cached(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-wrapped-lsp"
    project.mkdir()
    service = SerenaService(project)
    client = FakeClient()
    service.client = client
    cached_state(project, language_backend="LSP").save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    result = await service.call_wrapped_tool("find_symbol", {"name_path_pattern": "Foo"}, retry_safe=True)

    assert result["tool"] == "find_symbol"
    assert client.list_calls == 0
    assert client.tool_calls == 1


@pytest.mark.asyncio
async def test_wrapped_jetbrains_call_maps_tool_without_list_when_backend_is_explicit(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-wrapped-jb"
    project.mkdir()
    service = SerenaService(project, language_backend="JetBrains")
    client = FakeClient()
    service.client = client
    cached_state(project, language_backend="JetBrains").save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    result = await service.call_wrapped_tool(
        "find_symbol",
        {
            "name_path_pattern": "Foo",
            "depth": 0,
            "relative_path": "",
            "include_body": False,
            "include_info": False,
            "include_kinds": [],
            "exclude_kinds": [],
            "substring_matching": False,
            "max_matches": -1,
            "max_answer_chars": -1,
        },
        retry_safe=True,
    )

    assert result["tool"] == "jet_brains_find_symbol"
    assert result["arguments"]["relative_path"] is None
    assert client.list_calls == 0
    assert client.tool_calls == 1


@pytest.mark.asyncio
async def test_config_driven_backend_is_discovered_once_and_persisted(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-discover-jb"
    project.mkdir()
    service = SerenaService(project)
    client = FakeClient(tool_names=["jet_brains_find_symbol", "replace_symbol_body"])
    service.client = client
    cached_state(project, language_backend=None).save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    arguments = {
        "name_path_pattern": "Foo",
        "depth": 0,
        "relative_path": "",
        "include_body": False,
        "include_info": False,
        "include_kinds": [],
        "exclude_kinds": [],
        "substring_matching": False,
        "max_matches": -1,
        "max_answer_chars": -1,
    }
    first = await service.call_wrapped_tool("find_symbol", arguments, retry_safe=True)
    second = await service.call_wrapped_tool("find_symbol", arguments, retry_safe=True)

    assert first["tool"] == "jet_brains_find_symbol"
    assert second["tool"] == "jet_brains_find_symbol"
    assert client.list_calls == 1
    persisted = ServerState.load(service.paths.state_file)
    assert persisted is not None
    assert persisted.language_backend == "JetBrains"
    assert persisted.version == 3


@pytest.mark.asyncio
async def test_backend_independent_edit_does_not_require_backend_discovery(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-independent-edit"
    project.mkdir()
    service = SerenaService(project)
    client = FakeClient(tool_names=["replace_symbol_body"])
    service.client = client
    cached_state(project, language_backend=None).save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    result = await service.call_wrapped_tool(
        "replace_symbol_body",
        {"name_path": "Foo/bar", "relative_path": "Foo.cs", "body": "def bar(): pass"},
    )

    assert result["tool"] == "replace_symbol_body"
    assert client.list_calls == 0
    assert client.tool_calls == 1
