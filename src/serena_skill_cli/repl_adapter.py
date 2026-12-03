from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .edit_contract import validate_symbol_edit
from .errors import MCPCallError, MCPConnectionError, MCPSessionExpiredError, ReplSessionLostError, ServerStartError
from .repl_commands import build_wrapped_cell, decode_wrapped_result
from .service import SerenaService
from .state import ServerState

# Both released 2.x variants append this machine-identifiable block at the
# very end of initial_instructions; project prompts can contain other IDs.
_SESSION = re.compile(
    r"<session>\s*Your Serena session id is `([0-9a-f]{8})`\. "
    r"Pass it as the `(session(?:_id)?)` parameter to tools which require it\.\s*"
    r"</session>\s*</serena>\s*\Z"
)
_GUARD = "__serena_skill_cli_session"


def parse_session(instructions: object) -> tuple[str, str]:
    match = _SESSION.search(instructions) if isinstance(instructions, str) else None
    if match is None:
        raise ServerStartError("Serena initial_instructions did not provide a recognized REPL session")
    return match.group(1), match.group(2)


class ReplService(SerenaService):
    """One persistent REPL namespace per managed project/REPL server.

    All user cells are potentially mutating. Never replay an uncertain cell or
    run a cell in a replacement namespace without informing the caller first.
    """

    def __init__(
        self,
        project: Path,
        context: str = "ide",
        timeout: float = 30.0,
        startup_timeout: float = 120.0,
        serena_command: str | None = None,
        language_backend: str | None = None,
    ) -> None:
        super().__init__(
            project, context, timeout, startup_timeout, serena_command, language_backend, agent_interface="REPL"
        )

    async def _call_with_state(
        self, state: ServerState, tool: str, arguments: dict, *, unwrap_string_result: bool = True
    ) -> object:
        return await self.client.call_tool(
            state.url,
            tool,
            arguments,
            session_id=state.mcp_session_id,
            protocol_version=state.mcp_protocol_version,
            timeout=self._tool_timeout(state),
            unwrap_string_result=unwrap_string_result,
        )

    async def _call_repl(self, state: ServerState, code: str, *, unwrap_string_result: bool = True) -> object:
        parameter, session = state.serena_session_parameter, state.serena_session_id
        if parameter not in {"session", "session_id"} or not session:
            raise ReplSessionLostError("Missing Serena REPL session; restart the REPL server")
        # The HTTP transport's per-I/O timeout is not a total execution deadline.
        limit = self._tool_timeout(state)
        try:
            return await asyncio.wait_for(
                self._call_with_state(
                    state, "serena_repl", {parameter: session, "code": code},
                    unwrap_string_result=unwrap_string_result,
                ), timeout=limit
            )
        except TimeoutError as exc:
            raise MCPCallError("REPL execution timed out; result may be unknown; cell was not retried") from exc

    async def _new_namespace(self, state: ServerState) -> ServerState:
        instructions = await self._call_with_state(state, "initial_instructions", {})
        session, parameter = parse_session(instructions)
        updated = replace(state, agent_interface="REPL", serena_session_id=session, serena_session_parameter=parameter)
        # A private namespace marker distinguishes the same session ID from a
        # silently recreated upstream session after idle/LRU eviction.
        token = f"serena-skill-cli:{session}"
        result = await self._call_repl(
            updated,
            f"{_GUARD} = {token!r}\n"
            f"{_GUARD} + (':LSP' if hasattr(s, 'lsp') else ':JetBrains' if hasattr(s, 'jb') else ':unknown')",
        )
        if result not in (f"{token}:LSP", f"{token}:JetBrains", f"{token}:unknown"):
            raise ServerStartError("Serena failed to initialize the REPL namespace")
        backend = {f"{token}:LSP": "LSP", f"{token}:JetBrains": "JetBrains"}.get(str(result))
        updated = replace(updated, language_backend=backend)
        updated.save(self.paths.state_file)
        return updated

    async def _confirm_started_interface(self, state: ServerState) -> ServerState:
        names = await self._list_tools_with_state(state)
        if not {"serena_repl", "initial_instructions"}.issubset(names):
            raise ServerStartError(
                "Serena did not expose its REPL interface. Check the Serena version and project agent_interface; "
                "configuration files were not changed."
            )
        return await self._new_namespace(state)

    async def repl_lifecycle(self, *, restart: bool = False) -> ServerState:
        async with self.server_manager.lifecycle_lock():
            if restart:
                current = self.server_manager.load_state()
                if current is not None:
                    await self._discard_state_async(current)
            state, _started = await self._ensure_server_locked()
            return state

    async def restart(self) -> ServerState:
        return await self.repl_lifecycle(restart=True)

    async def status(self, *, probe: bool = False) -> dict:
        result = await super().status(probe=probe)
        result["agent_interface"] = "REPL"
        return result

    async def _check_namespace(self, state: ServerState) -> None:
        token = f"serena-skill-cli:{state.serena_session_id}"
        result = await self._call_repl(state, f"globals().get({_GUARD!r}, 'missing')")
        if result != token:
            await self._new_namespace(state)
            raise ReplSessionLostError("REPL namespace expired or was cleared. New session prepared; cell not executed.")

    async def execute(self, code: str) -> dict[str, object]:
        if not code.strip():
            raise ValueError("REPL code must not be empty")
        return await self._execute_cell(lambda _state: code)

    async def call_wrapped_tool(self, tool: str, arguments: dict, *, retry_safe: bool = False) -> object:
        validate_symbol_edit(tool, arguments)
        # All REPL cells retain the conservative no-ambiguous-replay policy,
        # even when the high-level operation would be read-only in Tools.
        result = await self._execute_cell(
            lambda state: build_wrapped_cell(tool, arguments, state.language_backend),
            unwrap_string_result=False,
        )
        return decode_wrapped_result(result["result"])

    async def _execute_cell(
        self, build_cell: Callable[[ServerState], str], *, unwrap_string_result: bool = True
    ) -> dict[str, object]:
        # Serialize namespace operations and server lifecycle across CLI
        # processes. Do not use the generic Tools recovery/replay policy.
        async with self.server_manager.lifecycle_lock():
            previous = self.server_manager.load_state()
            state, _started = await self._ensure_server_locked(probe_existing=False)
            if previous and previous.serena_session_id and (
                not self._same_generation(previous, state) or previous.serena_session_id != state.serena_session_id
            ):
                raise ReplSessionLostError("REPL server was replaced. New session prepared; cell not executed.")
            try:
                state = await self._ensure_session_locked(state)
                try:
                    await self._check_namespace(state)
                    result = await self._call_repl(
                        state, build_cell(state), unwrap_string_result=unwrap_string_result
                    )
                except MCPSessionExpiredError:
                    # HTTP 404 rejects the request before dispatch. The Serena
                    # namespace is independent of the MCP transport session.
                    state = await self._initialize_existing_server(state)
                    await self._check_namespace(state)
                    result = await self._call_repl(
                        state, build_cell(state), unwrap_string_result=unwrap_string_result
                    )
            except MCPConnectionError as exc:
                if isinstance(exc, MCPSessionExpiredError) or self.server_manager.is_live(state):
                    raise
                # Recover a dead server for the next call, not by replaying this cell.
                await self._ensure_server_locked(probe_existing=True)
                raise ReplSessionLostError(
                    "REPL connection lost. Replacement server prepared; cell not replayed."
                ) from exc
            return {"session": state.serena_session_id, "result": result}
