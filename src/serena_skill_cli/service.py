from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError, ServerStartError
from .mcp_client import MCPClient, MCPSessionInfo
from .server_manager import ServerManager, StartedServer
from .state import CURRENT_STATE_VERSION, ServerState
from .tools import BACKEND_INDEPENDENT_TOOLS, adapt_tool_call, infer_language_backend

T = TypeVar("T")
Operation = Callable[[ServerState], Awaitable[T]]


class _BackendResolutionRequired(Exception):
    """Raised when dispatch reached a different server before backend discovery completed."""


class _BackendDiscoveryError(Exception):
    def __init__(self, state: ServerState, cause: Exception):
        super().__init__(str(cause))
        self.state = state
        self.cause = cause


class _BackendInferenceError(Exception):
    def __init__(self, state: ServerState, cause: Exception):
        super().__init__(str(cause))
        self.state = state
        self.cause = cause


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
            # State v3 stored either the requested override or the effective
            # backend in the same field. Do not promote that ambiguous value.
            language_backend=None if state.version < CURRENT_STATE_VERSION else state.language_backend,
            version=CURRENT_STATE_VERSION,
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

    async def _ensure_session_locked(self, expected: ServerState) -> ServerState:
        if expected.has_cached_session:
            return expected
        current = self.server_manager.load_state()
        if current and current != expected and self._state_matches(current) and self._process_matches_state(current):
            if current.has_cached_session:
                return current
            expected = current
        if not current or not self._state_matches(current) or not self._process_matches_state(current):
            raise MCPConnectionError("Serena server state changed before MCP session initialization")
        return await self._initialize_existing_server(current)

    async def ensure_session(self, expected: ServerState) -> ServerState:
        if expected.has_cached_session:
            return expected
        async with self.server_manager.lifecycle_lock():
            return await self._ensure_session_locked(expected)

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

    async def _ensure_server_locked(self, *, probe_existing: bool = True) -> tuple[ServerState, StartedServer | None]:
        """Return a matching server, starting one if needed.

        Normal tool calls pass probe_existing=False. The cached MCP session is
        validated by the actual tools/call request instead of a separate probe.
        """
        state = self.server_manager.load_state()
        if state and self._state_matches(state) and self._process_matches_state(state):
            if not probe_existing:
                return state, None
            try:
                if state.has_cached_session:
                    try:
                        if await self.client.is_ready(
                            state.url,
                            session_id=state.mcp_session_id,
                            protocol_version=state.mcp_protocol_version,
                        ):
                            return state, None
                    except MCPSessionExpiredError:
                        return await self._initialize_existing_server(state, timeout=self.timeout), None
                return await self._initialize_existing_server(state, timeout=self.timeout), None
            except MCPConnectionError:
                pass

        if state:
            await self._discard_state_async(state)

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
                    state = await self._initialize_existing_server(started.state, timeout=min(5.0, remaining))
                    ready = True
                    return state, started
                except MCPConnectionError:
                    await asyncio.sleep(0.15)

            tail = self.log_tail(30)
            raise ServerStartError(
                f"Serena MCP did not become ready for {self.project}.\nLog: {self.paths.log_file}\n{tail}"
            )
        finally:
            if not ready:
                await self.server_manager.abort_start_async(started)

    async def ensure_server(self, *, probe_existing: bool = True) -> ServerState:
        async with self.server_manager.lifecycle_lock():
            state, _started = await self._ensure_server_locked(probe_existing=probe_existing)
            return state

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

    async def _operation_state_with_origin(self) -> tuple[ServerState, bool]:
        """Get one operation state and record whether this call created it."""
        session_error: MCPConnectionError | None = None
        async with self.server_manager.lifecycle_lock():
            state, started = await self._ensure_server_locked(probe_existing=False)
            try:
                state = await self._ensure_session_locked(state)
            except MCPConnectionError as exc:
                session_error = exc
        if session_error is not None:
            # Recovery may adopt a server started by another actor, so this
            # path cannot establish ownership of the returned process.
            return await self._recover_server(state), False
        return state, started is not None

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
        initial_state: ServerState | None = None,
    ) -> T:
        state = initial_state or await self._operation_state()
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

    @staticmethod
    def _same_generation(first: ServerState, second: ServerState) -> bool:
        return first.pid == second.pid and first.process_identity == second.process_identity and first.url == second.url

    async def _resolve_language_backend_locked(self, state: ServerState) -> tuple[ServerState, str]:
        if state.version >= CURRENT_STATE_VERSION and state.language_backend is not None:
            return state, state.language_backend
        tool_names = await self._list_tools_with_state(state)
        language_backend = infer_language_backend(tool_names)
        current = self.server_manager.load_state()
        if current is None or not self._same_generation(current, state) or not self._state_matches(current):
            raise _BackendResolutionRequired
        updated = replace(current, language_backend=language_backend, version=CURRENT_STATE_VERSION)
        updated.save(self.paths.state_file)
        return updated, language_backend

    async def _server_lifecycle(self, *, restart: bool = False) -> tuple[ServerState, str]:
        """Complete start/restart, including effective-backend binding, under one lock."""
        async with self.server_manager.lifecycle_lock():
            if restart:
                current = self.server_manager.load_state()
                if current is not None:
                    await self._discard_state_async(current)
            state, started = await self._ensure_server_locked(probe_existing=not restart)
            try:
                return await self._resolve_language_backend_locked(state)
            except _BackendResolutionRequired:
                raise MCPConnectionError("Serena server state changed during backend discovery")
            except Exception:
                if started is not None and not restart:
                    await self.server_manager.abort_start_async(started)
                raise

    async def resolve_language_backend(self) -> str:
        """Return the effective backend advertised by the exact managed server."""

        async def operation(state: ServerState) -> str:
            async with self.server_manager.lifecycle_lock():
                current = self.server_manager.load_state()
                if current is None or not self._same_generation(current, state) or not self._state_matches(current):
                    raise _BackendResolutionRequired
                _current, language_backend = await self._resolve_language_backend_locked(current)
                return language_backend

        while True:
            try:
                return await self._run_operation(
                    operation,
                    retry_safe=True,
                    recover_ambiguous_after_refresh=True,
                )
            except _BackendResolutionRequired:
                continue

    async def call_wrapped_tool(self, tool: str, arguments: dict, *, retry_safe: bool = False) -> object:
        if tool in BACKEND_INDEPENDENT_TOOLS:
            return await self.call_tool(tool, arguments, retry_safe=retry_safe)

        # Backend discovery is a retry-safe read; match the operation policy's
        # single recovery attempt, then preserve the original failure.
        discovery_cause: Exception | None = None
        while True:
            state, newly_started = await self._operation_state_with_origin()

            async def operation(state: ServerState) -> object:
                async with self.server_manager.lifecycle_lock():
                    current = self.server_manager.load_state()
                    if (
                        current is None
                        or not self._same_generation(current, state)
                        or not self._state_matches(current)
                        or not self._process_matches_state(current)
                    ):
                        raise _BackendResolutionRequired
                    try:
                        current, language_backend = await self._resolve_language_backend_locked(current)
                    except (MCPConnectionError, MCPCallError) as exc:
                        raise _BackendDiscoveryError(current, exc) from exc
                    except ValueError as exc:
                        raise _BackendInferenceError(current, exc) from exc
                    adapted_tool, adapted_arguments = adapt_tool_call(tool, arguments, language_backend)
                return await self._call_with_state(current, adapted_tool, adapted_arguments)

            try:
                return await self._run_operation(operation, retry_safe=retry_safe, initial_state=state)
            except _BackendResolutionRequired:
                continue
            except _BackendInferenceError as exc:
                if newly_started:
                    await self._rollback_new_generation(exc.state)
                raise exc.cause
            except _BackendDiscoveryError as exc:
                if discovery_cause is not None:
                    raise discovery_cause
                discovery_cause = exc.cause
                await self._recover_server(exc.state)

    async def _rollback_new_generation(self, expected: ServerState) -> None:
        async with self.server_manager.lifecycle_lock():
            current = self.server_manager.load_state()
            if current is not None and self._same_generation(current, expected):
                await self._discard_state_async(current)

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

    async def _discard_state_async(self, state: ServerState) -> None:
        await self.server_manager.discard_state_async(state)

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
                inspection.process_alive and inspection.port_listening and inspection.matching and (ready is not False)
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
        state, _language_backend = await self._server_lifecycle(restart=True)
        return state

    def log_tail(self, lines: int = 80, max_bytes: int = 256 * 1024) -> str:
        return self.server_manager.log_tail(lines=lines, max_bytes=max_bytes)
