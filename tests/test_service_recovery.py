from pathlib import Path

import pytest
from service_test_support import FakeClient, cached_state

import serena_skill_cli.server_manager as server_manager_module
from serena_skill_cli.errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError
from serena_skill_cli.service import SerenaService
from serena_skill_cli.state import ServerState


@pytest.mark.asyncio
async def test_reuses_ready_matching_server_and_cached_session(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient()
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    assert await service.ensure_server() == state
    assert service.client.ready_calls == 1
    assert service.client.initialize_calls == 0
    assert service.client.last_session == ("session-old", "2025-06-18")


@pytest.mark.asyncio
async def test_identityless_legacy_state_is_replaced_without_killing_unknown_pid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient()
    legacy = ServerState(
        project=str(project.resolve()),
        pid=123,
        port=19400,
        url="http://127.0.0.1:19400/mcp",
        context="ide",
        started_at=1.0,
        version=1,
    )
    legacy.save(service.paths.state_file)
    stopped = []

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid in {123, 456})
    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19401)
    monkeypatch.setattr(server_manager_module, "supports_agent_interface", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-456" if pid == 456 else None)
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19401)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    replacement_state = await service.ensure_server()

    assert replacement_state.pid == 456
    assert replacement_state.process_identity == "proc-456"
    assert replacement_state.mcp_session_id == "session-new"
    assert service.client.initialize_calls == 1
    assert stopped == []
    assert ServerState.load(service.paths.state_file) == replacement_state


@pytest.mark.asyncio
async def test_expired_session_refreshes_without_restarting_server_even_for_mutation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    killed = []
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda pid: killed.append(pid))

    class ExpiringClient(FakeClient):
        async def call_tool(self, _url, tool, arguments, **kwargs):
            self.tool_calls += 1
            self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
            if self.tool_calls == 1:
                raise MCPSessionExpiredError("expired")
            return {"tool": tool, "arguments": arguments}

    client = ExpiringClient()
    service.client = client

    result = await service.call_tool("rename_symbol", {"name_path": "Foo", "new_name": "Bar"}, retry_safe=False)

    assert result["tool"] == "rename_symbol"
    assert client.tool_calls == 2
    assert client.initialize_calls == 1
    assert killed == []
    refreshed = ServerState.load(service.paths.state_file)
    assert refreshed is not None
    assert refreshed.mcp_session_id == "session-new"


@pytest.mark.asyncio
async def test_status_probe_refreshes_expired_cached_session(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-expired-probe"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19400)

    class ExpiredProbeClient(FakeClient):
        async def is_ready(self, _url, **kwargs):
            self.ready_calls += 1
            self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
            if self.ready_calls == 1:
                raise MCPSessionExpiredError("expired")
            return True

    client = ExpiredProbeClient()
    service.client = client

    status = await service.status(probe=True)

    assert status["running"] is True
    assert status["mcp_ready"] is True
    assert status["mcp_session_cached"] is True
    assert client.ready_calls == 2
    assert client.initialize_calls == 1
    refreshed = ServerState.load(service.paths.state_file)
    assert refreshed is not None
    assert refreshed.mcp_session_id == "session-new"


@pytest.mark.asyncio
async def test_expired_session_disconnect_recovers_server_for_mutation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-expired-disconnect"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    class ExpireThenDisconnectClient(FakeClient):
        async def call_tool(self, _url, tool, arguments, **_kwargs):
            self.tool_calls += 1
            if self.tool_calls == 1:
                raise MCPSessionExpiredError("expired")
            if self.tool_calls == 2:
                raise MCPConnectionError("disconnected after refresh")
            return {"tool": tool, "arguments": arguments}

    client = ExpireThenDisconnectClient()
    service.client = client
    recovered = ServerState(**{**state.__dict__, "mcp_session_id": "session-recovered"})
    recovery_inputs = []

    async def recover(current):
        recovery_inputs.append(current)
        return recovered

    monkeypatch.setattr(service, "_recover_server", recover)

    result = await service.call_tool("rename_symbol", {"name_path": "Foo", "new_name": "Bar"})

    assert result["tool"] == "rename_symbol"
    assert client.tool_calls == 3
    assert recovery_inputs[0].mcp_session_id == "session-new"


@pytest.mark.asyncio
async def test_retry_safe_refresh_disconnect_recovers_server(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-retry-refresh-disconnect"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19400)

    class RetryRefreshDisconnectClient(FakeClient):
        async def call_tool(self, _url, tool, arguments, **_kwargs):
            self.tool_calls += 1
            if self.tool_calls == 1:
                raise MCPCallError("response lost")
            if self.tool_calls == 2:
                raise MCPSessionExpiredError("expired")
            if self.tool_calls == 3:
                raise MCPConnectionError("disconnected after refresh")
            return {"tool": tool, "arguments": arguments}

    client = RetryRefreshDisconnectClient()
    service.client = client
    recovered = ServerState(**{**state.__dict__, "mcp_session_id": "session-recovered"})
    recovery_inputs = []

    async def recover(current):
        recovery_inputs.append(current)
        return recovered

    monkeypatch.setattr(service, "_recover_server", recover)

    result = await service.call_tool("find_symbol", {"name_path_pattern": "Foo"}, retry_safe=True)

    assert result["tool"] == "find_symbol"
    assert client.tool_calls == 4
    assert recovery_inputs[0].mcp_session_id == "session-new"


@pytest.mark.asyncio
async def test_list_tools_refresh_disconnect_recovers_server(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-list-refresh-disconnect"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)

    class ExpireThenDisconnectListClient(FakeClient):
        async def list_tools(self, _url, **_kwargs):
            self.list_calls += 1
            if self.list_calls == 1:
                raise MCPSessionExpiredError("expired")
            if self.list_calls == 2:
                raise MCPConnectionError("disconnected after refresh")
            return ["find_symbol"]

    client = ExpireThenDisconnectListClient()
    service.client = client
    recovered = ServerState(**{**state.__dict__, "mcp_session_id": "session-recovered"})
    recovery_inputs = []

    async def recover(current):
        recovery_inputs.append(current)
        return recovered

    monkeypatch.setattr(service, "_recover_server", recover)

    assert await service.list_tools() == ["find_symbol"]
    assert client.list_calls == 3
    assert recovery_inputs[0].mcp_session_id == "session-new"


@pytest.mark.asyncio
async def test_call_tool_recovers_when_ensure_session_raises_connection_error(tmp_path: Path, monkeypatch):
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

    async def failing_ensure_session(expected):
        raise MCPConnectionError("session state changed")

    recovered = ServerState(**{**state.__dict__, "mcp_session_id": "session-recovered"})
    recovery_inputs = []

    async def recover(current):
        recovery_inputs.append(current)
        return recovered

    monkeypatch.setattr(service, "ensure_session", failing_ensure_session)
    monkeypatch.setattr(service, "_recover_server", recover)

    result = await service.call_tool("find_symbol", {"name_path_pattern": "Foo"})

    assert result["tool"] == "find_symbol"
    assert len(recovery_inputs) == 1
    assert client.tool_calls == 1


@pytest.mark.asyncio
async def test_list_tools_recovers_when_ensure_session_raises_connection_error(tmp_path: Path, monkeypatch):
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

    async def failing_ensure_session(expected):
        raise MCPConnectionError("session state changed")

    recovered = ServerState(**{**state.__dict__, "mcp_session_id": "session-recovered"})
    recovery_inputs = []

    async def recover(current):
        recovery_inputs.append(current)
        return recovered

    monkeypatch.setattr(service, "ensure_session", failing_ensure_session)
    monkeypatch.setattr(service, "_recover_server", recover)

    assert await service.list_tools() == ["find_symbol"]
    assert len(recovery_inputs) == 1
    assert client.list_calls == 1
