from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError, ServerStartError
from .mcp_client import MCPClient, MCPSessionInfo
from .server_manager import ServerManager
from .state import ServerState


class SerenaService:
    def __init__(
        self,
        project: Path,
        context: str = "ide",
        timeout: float = 30.0,
        startup_timeout: float = 120.0,
        serena_command: str | None = None,
    ):
        self.project = project.resolve()
        self.context = context
        self.timeout = timeout
        self.startup_timeout = max(startup_timeout, timeout)
        self.serena_command = serena_command
        self.server_manager = ServerManager(
            self.project,
            context=self.context,
            startup_timeout=self.startup_timeout,
            serena_command=self.serena_command,
        )
        self.paths = self.server_manager.paths
        self.client = MCPClient(timeout=timeout)

    def _state_with_session(self, state: ServerState, session: MCPSessionInfo) -> ServerState:
        return replace(
            state,
            mcp_session_id=session.session_id,
            mcp_protocol_version=session.protocol_version,
            version=2,
        )

    def _save_session(self, state: ServerState, session: MCPSessionInfo) -> ServerState:
        updated = self._state_with_session(state, session)
        updated.save(self.paths.state_file)
        return updated

    async def _initialize_existing_server(self, state: ServerState, *, timeout: float | None = None) -> ServerState:
        session = await self.client.initialize_session(state.url, timeout=timeout)
        return self._save_session(state, session)

    def _process_matches_state(self, state: ServerState) -> bool:
        return self.server_manager.process_matches_state(state)

    async def ensure_session(self, expected: ServerState) -> ServerState:
        if expected.has_cached_session:
            return expected
        async with self.server_manager.lifecycle_lock():
            current = self.server_manager.load_state()
            if (
                current
                and current != expected
                and self._state_matches(current)
                and self._process_matches_state(current)
            ):
                if current.has_cached_session:
                    return current
                expected = current
            if not current or not self._state_matches(current) or not self._process_matches_state(current):
                raise MCPConnectionError("Serena server state changed before MCP session initialization")
            return await self._initialize_existing_server(current)

    async def refresh_session(self, expected: ServerState) -> ServerState:
        """Replace only the MCP session, keeping the warm Serena/LSP process alive."""
        async with self.server_manager.lifecycle_lock():
            current = self.server_manager.load_state()
            if (
                current
                and current != expected
                and self._state_matches(current)
                and self._process_matches_state(current)
            ):
                if current.has_cached_session:
                    return current
                expected = current
            if not current or not self._state_matches(current) or not self._process_matches_state(current):
                raise MCPConnectionError("Serena server disappeared while refreshing the MCP session")
            return await self._initialize_existing_server(current)

    async def ensure_server(self, *, probe_existing: bool = True) -> ServerState:
        """Return a matching server, starting one if needed.

        Normal tool calls pass probe_existing=False. The cached MCP session is
        validated by the actual tools/call request instead of a separate probe.
        """
        async with self.server_manager.lifecycle_lock():
            state = self.server_manager.load_state()
            if state and self._state_matches(state) and self._process_matches_state(state):
                if not probe_existing:
                    return state
                try:
                    if state.has_cached_session:
                        try:
                            if await self.client.is_ready(
                                state.url,
                                session_id=state.mcp_session_id,
                                protocol_version=state.mcp_protocol_version,
                            ):
                                return state
                        except MCPSessionExpiredError:
                            return await self._initialize_existing_server(state, timeout=self.timeout)
                    return await self._initialize_existing_server(state, timeout=self.timeout)
                except MCPConnectionError:
                    pass

            if state:
                self._discard_state(state)

            started = await self.server_manager.start_server()
            ready = False
            try:
                # Once Serena owns the listening socket, other projects can safely
                # allocate ports while this project finishes MCP/LSP initialization.
                while time.monotonic() < started.deadline:
                    if started.process.poll() is not None:
                        break
                    remaining = max(0.1, started.deadline - time.monotonic())
                    try:
                        state = await self._initialize_existing_server(
                            started.state, timeout=min(5.0, remaining)
                        )
                        ready = True
                        return state
                    except MCPConnectionError:
                        await asyncio.sleep(0.15)

                tail = self.log_tail(30)
                raise ServerStartError(
                    f"Serena MCP did not become ready for {self.project}.\nLog: {self.paths.log_file}\n{tail}"
                )
            finally:
                if not ready:
                    self.server_manager.abort_start(started)

    def _tool_timeout(self, state: ServerState) -> float:
        age = max(0.0, time.time() - state.started_at)
        startup_remaining = max(0.0, self.startup_timeout - age)
        return max(self.timeout, min(self.startup_timeout, startup_remaining))

    async def _call_with_state(self, state: ServerState, tool: str, arguments: dict) -> object:
        return await self.client.call_tool(
            state.url,
            tool,
            arguments,
            session_id=state.mcp_session_id,
            protocol_version=state.mcp_protocol_version,
            timeout=self._tool_timeout(state),
        )

    async def _recover_server(self, state: ServerState) -> ServerState:
        await self._invalidate_matching_state(state)
        recovered = await self.ensure_server(probe_existing=True)
        return await self.ensure_session(recovered)

    async def call_tool(self, tool: str, arguments: dict, *, retry_safe: bool = False) -> object:
        """Fast-path one tool call, recovering once when retrying is safe."""
        state = await self.ensure_server(probe_existing=False)
        try:
            state = await self.ensure_session(state)
        except MCPConnectionError:
            state = await self._recover_server(state)
        try:
            return await self._call_with_state(state, tool, arguments)
        except MCPSessionExpiredError:
            # Serena's session manager returns 404 before dispatch for an unknown
            # session, so refreshing and retrying is safe even for edit tools.
            try:
                state = await self.refresh_session(state)
                return await self._call_with_state(state, tool, arguments)
            except MCPConnectionError:
                state = await self._recover_server(state)
                return await self._call_with_state(state, tool, arguments)
        except SerenaToolError:
            raise
        except MCPConnectionError:
            # The TCP connection never reached the operation phase.
            state = await self._recover_server(state)
            return await self._call_with_state(state, tool, arguments)
        except MCPCallError as first_error:
            # The request may already have executed. Never auto-retry a mutating
            # call because insert/rename/delete could be applied twice. Read-only
            # requests may be repeated once on the same live session.
            if not retry_safe:
                raise first_error
            if self.server_manager.is_live(state):
                try:
                    return await self._call_with_state(state, tool, arguments)
                except MCPSessionExpiredError:
                    try:
                        state = await self.refresh_session(state)
                        return await self._call_with_state(state, tool, arguments)
                    except (MCPConnectionError, MCPCallError):
                        pass
                except (MCPConnectionError, MCPCallError):
                    pass
            state = await self._recover_server(state)
            return await self._call_with_state(state, tool, arguments)

    async def _list_tools_with_state(self, state: ServerState) -> list[str]:
        return await self.client.list_tools(
            state.url,
            session_id=state.mcp_session_id,
            protocol_version=state.mcp_protocol_version,
            timeout=self._tool_timeout(state),
        )

    async def list_tools(self) -> list[str]:
        state = await self.ensure_server(probe_existing=False)
        try:
            state = await self.ensure_session(state)
        except MCPConnectionError:
            state = await self._recover_server(state)
        try:
            return await self._list_tools_with_state(state)
        except MCPSessionExpiredError:
            try:
                state = await self.refresh_session(state)
                return await self._list_tools_with_state(state)
            except (MCPConnectionError, MCPCallError):
                state = await self._recover_server(state)
                return await self._list_tools_with_state(state)
        except MCPConnectionError:
            state = await self._recover_server(state)
            return await self._list_tools_with_state(state)
        except MCPCallError:
            # tools/list is read-only, so an ambiguous response can be retried.
            if self.server_manager.is_live(state):
                try:
                    return await self._list_tools_with_state(state)
                except MCPSessionExpiredError:
                    try:
                        state = await self.refresh_session(state)
                        return await self._list_tools_with_state(state)
                    except (MCPConnectionError, MCPCallError):
                        pass
                except (MCPConnectionError, MCPCallError):
                    pass
            state = await self._recover_server(state)
            return await self._list_tools_with_state(state)

    def _same_project(self, state: ServerState) -> bool:
        return self.server_manager.same_project(state)

    def _state_matches(self, state: ServerState) -> bool:
        return self.server_manager.state_matches(state)

    def _discard_state(self, state: ServerState) -> None:
        self.server_manager.discard_state(state)

    async def _invalidate_matching_state(self, expected: ServerState) -> None:
        await self.server_manager.invalidate_matching_state(expected)

    async def status(self, *, probe: bool = False) -> dict:
        inspection = self.server_manager.inspect()
        state = inspection.state
        if state is None:
            return {"running": False, "project": str(self.project)}
        if not inspection.same_project:
            return {
                "running": False,
                "project": str(self.project),
                "stale_state": True,
                "log": str(self.paths.log_file),
            }
        ready: bool | None = None
        if probe and inspection.process_alive and inspection.port_listening and inspection.matching:
            try:
                state = await self.ensure_session(state)
                ready = await self.client.is_ready(
                    state.url,
                    session_id=state.mcp_session_id,
                    protocol_version=state.mcp_protocol_version,
                )
            except MCPSessionExpiredError:
                try:
                    state = await self.refresh_session(state)
                    ready = await self.client.is_ready(
                        state.url,
                        session_id=state.mcp_session_id,
                        protocol_version=state.mcp_protocol_version,
                    )
                except (MCPConnectionError, MCPSessionExpiredError):
                    ready = False
            except MCPConnectionError:
                ready = False
        return {
            "running": bool(
                inspection.process_alive
                and inspection.port_listening
                and inspection.matching
                and (ready is not False)
            ),
            "process_alive": inspection.process_alive,
            "port_listening": inspection.port_listening,
            "mcp_session_cached": state.has_cached_session,
            "mcp_ready": ready,
            "project": state.project,
            "pid": state.pid,
            "port": state.port,
            "url": state.url,
            "context": state.context,
            "log": str(self.paths.log_file),
        }

    def stop(self) -> None:
        self.server_manager.stop()

    async def restart(self) -> ServerState:
        await asyncio.to_thread(self.stop)
        return await self.ensure_server()

    def log_tail(self, lines: int = 80, max_bytes: int = 256 * 1024) -> str:
        return self.server_manager.log_tail(lines=lines, max_bytes=max_bytes)
