from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, SerenaToolError
from .state import ServerState

T = TypeVar("T")
Operation = Callable[[ServerState], Awaitable[T]]


class OperationRunner:
    """Own dispatch retry policy, independently of process and backend discovery."""

    def __init__(
        self,
        operation_state: Callable[[], Awaitable[ServerState]],
        recover_server: Operation[ServerState],
        refresh_session: Operation[ServerState],
        is_live: Callable[[ServerState], bool],
    ) -> None:
        self.operation_state = operation_state
        self.recover_server = recover_server
        self.refresh_session = refresh_session
        self.is_live = is_live

    async def _recover_and_run(self, state: ServerState, operation: Operation[T]) -> T:
        state = await self.recover_server(state)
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
        if self.is_live(state):
            try:
                return await operation(state)
            except MCPSessionExpiredError:
                return await self._refresh_and_run(state, operation, recover_ambiguous=True)
            except (MCPConnectionError, MCPCallError):
                pass
        return await self._recover_and_run(state, operation)

    async def run(
        self,
        operation: Operation[T],
        *,
        retry_safe: bool,
        recover_ambiguous_after_refresh: bool = False,
        initial_state: ServerState | None = None,
    ) -> T:
        state = initial_state or await self.operation_state()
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
