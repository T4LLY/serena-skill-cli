from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError, ServerStartError
from .mcp_client import MCPClient, MCPSessionInfo
from .server_manager import ServerManager
from .state import ServerState
from .tools import BACKEND_INDEPENDENT_TOOLS, adapt_tool_call, infer_language_backend

T = TypeVar("T")
Operation = Callable[[ServerState], Awaitable[T]]


class SerenaService:
    def __init__(
        self,
        project: Path,
        context: str = "ide",
        timeout: float = 30.0,
        startup_timeout: float = 120.0,
        serena_command: str | None = None,
        language_backend: str | None = None,
    ):
        self.project = project.resolve()
        self.context = context
        self.timeout = timeout
        self.startup_timeout = max(startup_timeout, timeout)
        self.serena_command = serena_command
        self.language_backend = language_backend
        self.server_manager = ServerManager(
            self.project,
            context=self.context,
            startup_timeout=self.startup_timeout,
            serena_command=self.serena_command,
            language_backend=self.language_backend,
        )
        self.paths = self.server_manager.paths
        self.client = MCPClient(timeout=timeout)

    def _state_with_session(self, state: ServerState, session: MCPSessionInfo) -> ServerState:
        return replace(
            state,
            mcp_session_id=session.session_id,
            mcp_protocol_version=session.protocol_version,
            version=3,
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

    async def _operation_state(self) -> ServerState:
        state = await self.ensure_server(probe_existing=False)
        try:
            return await self.ensure_session(state)
        except MCPConnectionError:
            return await self._recover_server(state)

    async def _recover_and_run(self, state: ServerState, operation: Operation[T]) -> T:
        state = await self._recover_server(state)
        return await operation(state)

    async def _refresh_and_run(
        self,
        state: ServerState,
        operation: Operation[T],
        *,
        recover_ambiguous: bool,
    ) -> T:
        """Refresh an expired session and preserve the caller's retry contract."""
        try:
            state = await self.refresh_session(state)
            return await operation(state)
        except MCPConnectionError:
            return await self._recover_and_run(state, operation)
        except MCPCallError:
            if not recover_ambiguous:
                raise
            return await self._recover_and_run(state, operation)

    async def _retry_ambiguous(self, state: ServerState, operation: Operation[T]) -> T:
        """Retry a read-only operation once on the live session before recovery."""
        if self.server_manager.is_live(state):
            try:
                return await operation(state)
            except MCPSessionExpiredError:
                return await self._refresh_and_run(state, operation, recover_ambiguous=True)
            except (MCPConnectionError, MCPCallError):
                pass
        return await self._recover_and_run(state, operation)

    async def _run_operation(
        self,
        operation: Operation[T],
        *,
        retry_safe: bool,
        recover_ambiguous_after_refresh: bool = False,
    ) -> T:
        state = await self._operation_state()
        try:
            return await operation(state)
        except MCPSessionExpiredError:
            # Serena returns 404 before dispatch for an unknown session, so the
            # first retry after refreshing the session is safe even for edits.
            return await self._refresh_and_run(
                state,
                operation,
                recover_ambiguous=recover_ambiguous_after_refresh,
            )
        except SerenaToolError:
            raise
        except MCPConnectionError:
            # The TCP connection never reached the operation phase.
            return await self._recover_and_run(state, operation)
        except MCPCallError:
            # The request may already have executed. Only callers that explicitly
            # mark the operation retry-safe may repeat an ambiguous request.
            if not retry_safe:
                raise
            return await self._retry_ambiguous(state, operation)

    async def call_tool(self, tool: str, arguments: dict, *, retry_safe: bool = False) -> object:
        """Fast-path one raw Serena tool call, recovering once when retrying is safe."""

        async def operation(state: ServerState) -> object:
            return await self._call_with_state(state, tool, arguments)

        return await self._run_operation(operation, retry_safe=retry_safe)

    async def _persist_language_backend(self, expected: ServerState, language_backend: str) -> None:
        async with self.server_manager.lifecycle_lock():
            current = self.server_manager.load_state()
            if current is None:
                return
            same_server = (
                current.pid == expected.pid
                and current.process_identity == expected.process_identity
                and current.url == expected.url
                and current.mcp_session_id == expected.mcp_session_id
                and current.mcp_protocol_version == expected.mcp_protocol_version
            )
            if not same_server or current.language_backend is not None:
                return
            replace(current, language_backend=language_backend, version=3).save(self.paths.state_file)

    async def resolve_language_backend(self) -> str:
        """Return the effective Serena backend, discovering config-driven backends once."""
        if self.language_backend is not None:
            return self.language_backend

        async def operation(state: ServerState) -> str:
            if state.language_backend is not None:
                return state.language_backend
            tool_names = await self._list_tools_with_state(state)
            language_backend = infer_language_backend(tool_names)
            await self._persist_language_backend(state, language_backend)
            return language_backend

        return await self._run_operation(
            operation,
            retry_safe=True,
            recover_ambiguous_after_refresh=True,
        )

    async def call_wrapped_tool(self, tool: str, arguments: dict, *, retry_safe: bool = False) -> object:
        if tool in BACKEND_INDEPENDENT_TOOLS:
            return await self.call_tool(tool, arguments, retry_safe=retry_safe)
        resolved_backend = await self.resolve_language_backend()

        async def operation(state: ServerState) -> object:
            # Prefer backend data attached to the exact server being called. This
            # also handles a concurrent explicit backend restart between discovery
            # and dispatch without sending the old backend's tool name.
            language_backend = state.language_backend or resolved_backend
            adapted_tool, adapted_arguments = adapt_tool_call(tool, arguments, language_backend)
            return await self._call_with_state(state, adapted_tool, adapted_arguments)

        return await self._run_operation(operation, retry_safe=retry_safe)

    async def _list_tools_with_state(self, state: ServerState) -> list[str]:
        return await self.client.list_tools(
            state.url,
            session_id=state.mcp_session_id,
            protocol_version=state.mcp_protocol_version,
            timeout=self._tool_timeout(state),
        )

    async def list_tools(self) -> list[str]:
        return await self._run_operation(
            self._list_tools_with_state,
            retry_safe=True,
            recover_ambiguous_after_refresh=True,
        )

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
            "language_backend": state.language_backend,
            "log": str(self.paths.log_file),
        }

    def stop(self) -> None:
        self.server_manager.stop()

    async def restart(self) -> ServerState:
        await asyncio.to_thread(self.stop)
        return await self.ensure_server()

    def log_tail(self, lines: int = 80, max_bytes: int = 256 * 1024) -> str:
        return self.server_manager.log_tail(lines=lines, max_bytes=max_bytes)
