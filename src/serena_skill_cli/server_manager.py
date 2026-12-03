from __future__ import annotations

import asyncio
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import ServerStartError
from .locking import FileLock
from .paths import ProjectPaths
from .ports import allocate_port, is_listening
from .process import process_alive, process_identity, spawn_server, stop_process, supports_agent_interface
from .state import BACKEND_STATE_VERSION, SUPPORTED_STATE_VERSIONS, ServerState, remove_state


@dataclass(frozen=True)
class ServerInspection:
    state: ServerState | None
    same_project: bool
    process_alive: bool
    port_listening: bool
    matching: bool


@dataclass(frozen=True)
class StartedServer:
    state: ServerState
    process: subprocess.Popen
    process_identity: str
    deadline: float


class ServerManager:
    """Own Serena process, persisted state, port allocation, and lifecycle locks."""

    def __init__(
        self,
        project: Path,
        *,
        context: str,
        startup_timeout: float,
        serena_command: str | None = None,
        language_backend: str | None = None,
        agent_interface: str = "tools",
    ) -> None:
        self.project = project.resolve()
        self.context = context
        self.startup_timeout = startup_timeout
        self.serena_command = serena_command
        self.language_backend = language_backend
        if agent_interface not in {"tools", "REPL"}:
            raise ValueError(f"Unknown Serena interface: {agent_interface}")
        self.agent_interface = agent_interface
        self.paths = ProjectPaths.for_project(self.project, agent_interface=agent_interface)

    def lifecycle_lock(self) -> FileLock:
        return FileLock(self.paths.lock_file, timeout=self.startup_timeout)

    def load_state(self) -> ServerState | None:
        return ServerState.load(self.paths.state_file)

    def process_matches_state(self, state: ServerState) -> bool:
        if state.process_identity is None or not process_alive(state.pid):
            return False
        return process_identity(state.pid) == state.process_identity

    def port_is_listening(self, port: int) -> bool:
        return is_listening(port)

    def is_live(self, state: ServerState) -> bool:
        return self.process_matches_state(state) and self.port_is_listening(state.port)

    def same_project(self, state: ServerState) -> bool:
        try:
            return Path(state.project).resolve() == self.project
        except (OSError, RuntimeError, ValueError):
            return False

    def state_matches(self, state: ServerState) -> bool:
        if (
            state.version not in SUPPORTED_STATE_VERSIONS
            or not self.same_project(state)
            or state.context != self.context
            or state.agent_interface != self.agent_interface
            or (self.agent_interface == "REPL" and not state.serena_session_id)
        ):
            return False
        # Before state v4, language_backend mixed the requested override with
        # the backend Serena actually exposed. Restart once rather than reuse
        # an ambiguous legacy server for an explicit override.
        return self.language_backend is None or (
            state.version >= BACKEND_STATE_VERSION and state.language_backend_override == self.language_backend
        )

    def inspect(self) -> ServerInspection:
        state = self.load_state()
        if state is None:
            return ServerInspection(None, False, False, False, False)
        same_project = self.same_project(state)
        if not same_project:
            return ServerInspection(state, False, False, False, False)
        alive = self.process_matches_state(state)
        listening = alive and self.port_is_listening(state.port)
        matching = self.state_matches(state)
        return ServerInspection(state, True, alive, listening, matching)

    def discard_state(self, state: ServerState) -> None:
        if (
            self.same_project(state)
            and state.process_identity is not None
            and process_identity(state.pid) == state.process_identity
        ):
            stop_process(state.pid, expected_identity=state.process_identity)
        remove_state(self.paths.state_file)

    async def discard_state_async(self, state: ServerState) -> None:
        if (
            self.same_project(state)
            and state.process_identity is not None
            and process_identity(state.pid) == state.process_identity
        ):
            await asyncio.to_thread(stop_process, state.pid, expected_identity=state.process_identity)
        remove_state(self.paths.state_file)

    async def invalidate_matching_state(self, expected: ServerState) -> None:
        async with self.lifecycle_lock():
            current = self.load_state()
            if current is None or current != expected:
                return
            await self.discard_state_async(current)

    async def start_server(self) -> StartedServer:
        """Start Serena and return once it owns the selected listening socket.

        The caller must hold the project lifecycle lock while startup continues
        through MCP initialization. The global port lock is held only until the
        process is listening, so other projects are not blocked by LSP startup.
        """
        proc: subprocess.Popen | None = None
        identity: str | None = None
        listening = False
        try:
            # Launcher inspection can involve uv resolving the executable. Do not hold the global port lock.
            agent_interface_supported = await asyncio.to_thread(
                supports_agent_interface, self.project, self.serena_command, timeout=self.startup_timeout
            )
            global_lock = self.paths.root / "ports.lock"
            async with FileLock(global_lock, timeout=self.startup_timeout):
                port = allocate_port(self.project)
                proc = spawn_server(
                    self.project,
                    port,
                    self.context,
                    self.paths.log_file,
                    command=self.serena_command,
                    language_backend=self.language_backend,
                    agent_interface_supported=agent_interface_supported,
                    agent_interface=self.agent_interface,
                )
                for attempt in range(3):
                    if proc.poll() is not None:
                        break
                    identity = process_identity(proc.pid)
                    if identity is not None:
                        break
                    if attempt < 2:
                        await asyncio.sleep(0.05)
                if identity is None:
                    raise ServerStartError(
                        f"Could not establish Serena process identity for pid {proc.pid}; "
                        "refusing to persist unsafe server state"
                    )
                state = ServerState(
                    project=str(self.project),
                    pid=proc.pid,
                    port=port,
                    url=f"http://127.0.0.1:{port}/mcp",
                    context=self.context,
                    started_at=time.time(),
                    process_identity=identity,
                    language_backend=None,
                    language_backend_override=self.language_backend,
                    agent_interface=None,
                )
                state.save(self.paths.state_file)
                deadline = time.monotonic() + self.startup_timeout
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    if is_listening(port):
                        # The availability probe cannot reserve a port for Serena.
                        # Re-check the child after observing a listener so a process
                        # that lost the bind race is not mistaken for that listener.
                        if proc.poll() is not None:
                            break
                        listening = True
                        return StartedServer(state, proc, identity, deadline)
                    await asyncio.sleep(0.15)

            tail = self.log_tail(30)
            raise ServerStartError(
                f"Serena MCP did not become ready for {self.project}.\nLog: {self.paths.log_file}\n{tail}"
            )
        finally:
            if proc is not None and not listening:
                await self._stop_started_process_async(proc, identity)
                remove_state(self.paths.state_file)

    @staticmethod
    def _stop_started_process(proc: subprocess.Popen, identity: str | None) -> None:
        if identity is not None:
            stop_process(proc.pid, expected_identity=identity)
        elif proc.poll() is None:
            stop_process(proc.pid)

    @staticmethod
    async def _stop_started_process_async(proc: subprocess.Popen, identity: str | None) -> None:
        if identity is not None:
            await asyncio.to_thread(stop_process, proc.pid, expected_identity=identity)
        elif proc.poll() is None:
            await asyncio.to_thread(stop_process, proc.pid)

    def abort_start(self, started: StartedServer) -> None:
        self._stop_started_process(started.process, started.process_identity)
        remove_state(self.paths.state_file)

    async def abort_start_async(self, started: StartedServer) -> None:
        await self._stop_started_process_async(started.process, started.process_identity)
        remove_state(self.paths.state_file)

    def stop(self) -> None:
        with FileLock(self.paths.lock_file, timeout=self.startup_timeout):
            state = self.load_state()
            if state:
                self.discard_state(state)
            else:
                remove_state(self.paths.state_file)

    def log_tail(self, lines: int = 80, max_bytes: int = 256 * 1024) -> str:
        try:
            with self.paths.log_file.open("rb") as file:
                file.seek(0, 2)
                size = file.tell()
                file.seek(max(0, size - max_bytes))
                data = file.read().decode("utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return ""
        return "\n".join(data[-max(1, lines) :])
