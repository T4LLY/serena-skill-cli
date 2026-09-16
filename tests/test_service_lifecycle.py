from pathlib import Path

import pytest
from service_test_support import FakeClient, cached_state

import serena_skill_cli.server_manager as server_manager_module
from serena_skill_cli.errors import ServerStartError
from serena_skill_cli.mcp_client import MCPSessionInfo
from serena_skill_cli.service import SerenaService
from serena_skill_cli.state import ServerState


def test_mismatched_state_never_kills_foreign_pid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo"
    foreign = tmp_path / "other"
    project.mkdir()
    foreign.mkdir()
    service = SerenaService(project)
    state = ServerState(
        project=str(foreign.resolve()),
        pid=999,
        port=19400,
        url="http://127.0.0.1:19400/mcp",
        context="ide",
        started_at=1.0,
    )
    state.save(service.paths.state_file)
    killed: list[int] = []
    monkeypatch.setattr(server_manager_module, "process_alive", lambda _pid: True)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda pid: killed.append(pid))

    service.stop()

    assert killed == []
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_status_is_local_by_default_and_probe_is_explicit(tmp_path: Path, monkeypatch):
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
    monkeypatch.setattr(server_manager_module, "is_listening", lambda port: port == 19400)

    local = await service.status()
    assert local["running"] is True
    assert local["mcp_ready"] is None
    assert client.ready_calls == 0

    probed = await service.status(probe=True)
    assert probed["running"] is True
    assert probed["mcp_ready"] is True
    assert client.ready_calls == 1


def test_reused_pid_is_not_terminated_when_process_identity_changed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-pid"
    project.mkdir()
    service = SerenaService(project)
    state = ServerState(
        project=str(project.resolve()),
        pid=123,
        port=19400,
        url="http://127.0.0.1:19400/mcp",
        context="ide",
        started_at=1.0,
        process_identity="original-process",
    )
    state.save(service.paths.state_file)
    stopped = []
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "reused-process")
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    service.stop()

    assert stopped == []
    assert not service.paths.state_file.exists()


def test_legacy_state_is_removed_without_terminating_pid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-legacy-pid"
    project.mkdir()
    service = SerenaService(project)
    state = ServerState(
        project=str(project.resolve()),
        pid=123,
        port=19400,
        url="http://127.0.0.1:19400/mcp",
        context="ide",
        started_at=1.0,
        version=1,
    )
    state.save(service.paths.state_file)
    stopped = []
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    service.stop()

    assert stopped == []
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_global_port_lock_is_released_before_mcp_initialization(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-port-lock"
    project.mkdir()
    service = SerenaService(project)
    active_locks: set[Path] = set()
    global_lock = service.paths.root / "ports.lock"

    class RecordingLock:
        def __init__(self, path, **_kwargs):
            self.path = path

        async def __aenter__(self):
            active_locks.add(self.path)
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            active_locks.remove(self.path)

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    class InitializingClient(FakeClient):
        async def initialize_session(self, _url, **_kwargs):
            assert global_lock not in active_locks
            self.initialize_calls += 1
            return MCPSessionInfo("session-new", "2025-06-18")

    service.client = InitializingClient()
    monkeypatch.setattr(server_manager_module, "FileLock", RecordingLock)
    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-456")
    monkeypatch.setattr(server_manager_module, "is_listening", lambda _port: True)

    state = await service.ensure_server()

    assert state.pid == 456
    assert service.client.initialize_calls == 1


@pytest.mark.asyncio
async def test_ensure_server_cleans_up_when_initial_state_save_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-save-failure"
    project.mkdir()
    service = SerenaService(project)
    stopped = []

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-456")
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))
    monkeypatch.setattr(ServerState, "save", lambda *_args: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        await service.ensure_server()

    assert stopped == [((456,), {"expected_identity": "proc-456"})]
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_async_state_discard_runs_process_shutdown_in_a_thread(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-async-stop"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project)
    state.save(service.paths.state_file)
    calls = []

    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-123")

    def stop(_pid, **_kwargs):
        calls.append("stop")

    async def to_thread(function, *args, **kwargs):
        calls.append((function, args, kwargs))
        return function(*args, **kwargs)

    monkeypatch.setattr(server_manager_module, "stop_process", stop)
    monkeypatch.setattr(server_manager_module.asyncio, "to_thread", to_thread)

    await service._invalidate_matching_state(state)

    assert calls[0] == (stop, (123,), {"expected_identity": "proc-123"})
    assert calls[1] == "stop"


@pytest.mark.asyncio
async def test_start_refuses_to_persist_state_without_process_identity(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-no-identity"
    project.mkdir()
    service = SerenaService(project)
    stopped = []
    saves = []

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: None)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))
    monkeypatch.setattr(ServerState, "save", lambda *_args: saves.append(True))

    with pytest.raises(ServerStartError, match="process identity"):
        await service.ensure_server()

    assert saves == []
    assert stopped == [((456,), {})]
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_start_rejects_foreign_listener_when_child_loses_bind_race(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-port-race"
    project.mkdir()
    service = SerenaService(project)
    client = FakeClient()
    service.client = client
    stopped = []

    class LosingProc:
        pid = 789

        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls == 1 else 1

    proc = LosingProc()
    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: proc)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-789")
    monkeypatch.setattr(server_manager_module, "is_listening", lambda _port: True)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    with pytest.raises(ServerStartError):
        await service.ensure_server()

    assert client.initialize_calls == 0
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_start_rolls_back_only_new_server_when_backend_inference_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-inference-start"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient(tool_names=["unknown_tool"])
    stopped = []

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-456")
    monkeypatch.setattr(server_manager_module, "is_listening", lambda _port: True)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    with pytest.raises(ValueError, match="Could not infer Serena language backend"):
        await service._server_lifecycle()

    assert stopped == [((456,), {"expected_identity": "proc-456"})]
    assert not service.paths.state_file.exists()


@pytest.mark.asyncio
async def test_restart_keeps_healthy_server_when_backend_inference_fails(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-inference-restart"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient(tool_names=["unknown_tool"])
    stopped = []

    class FakeProc:
        pid = 456

        def poll(self):
            return None

    monkeypatch.setattr(server_manager_module, "allocate_port", lambda _project: 19400)
    monkeypatch.setattr(server_manager_module, "spawn_server", lambda *_args, **_kwargs: FakeProc())
    monkeypatch.setattr(server_manager_module, "process_identity", lambda _pid: "proc-456")
    monkeypatch.setattr(server_manager_module, "is_listening", lambda _port: True)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    with pytest.raises(ValueError, match="Could not infer Serena language backend"):
        await service.restart()

    persisted = ServerState.load(service.paths.state_file)
    assert stopped == []
    assert persisted is not None
    assert persisted.pid == 456


@pytest.mark.asyncio
async def test_backend_inference_failure_does_not_stop_existing_server(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-inference-existing"
    project.mkdir()
    service = SerenaService(project)
    service.client = FakeClient(tool_names=["unknown_tool"])
    state = cached_state(project, language_backend=None)
    state.save(service.paths.state_file)
    stopped = []
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    monkeypatch.setattr(server_manager_module, "stop_process", lambda *args, **kwargs: stopped.append((args, kwargs)))

    with pytest.raises(ValueError, match="Could not infer Serena language backend"):
        await service._server_lifecycle()

    assert stopped == []
    assert ServerState.load(service.paths.state_file) == state


def test_explicit_backend_reuses_state_started_with_same_override_when_effective_backend_differs(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-project-override"
    project.mkdir()
    service = SerenaService(project, language_backend="JetBrains")
    state = cached_state(
        project,
        language_backend="LSP",
        language_backend_override="JetBrains",
    )

    assert service.server_manager.state_matches(state) is True


def test_explicit_backend_does_not_reuse_state_started_with_another_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-mismatch"
    project.mkdir()
    service = SerenaService(project, language_backend="JetBrains")
    state = cached_state(
        project,
        language_backend="JetBrains",
        language_backend_override="LSP",
    )

    assert service.server_manager.state_matches(state) is False


def test_explicit_backend_does_not_reuse_ambiguous_v3_state(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-v3"
    project.mkdir()
    service = SerenaService(project, language_backend="JetBrains")
    state = cached_state(project, language_backend="JetBrains")
    state = ServerState(**{**state.__dict__, "version": 3})

    assert service.server_manager.state_matches(state) is False


def test_unspecified_backend_can_reuse_config_driven_state(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "repo-backend-auto"
    project.mkdir()
    service = SerenaService(project)
    state = cached_state(project, language_backend="JetBrains")

    assert service.server_manager.state_matches(state) is True
