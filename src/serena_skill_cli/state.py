from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

CURRENT_STATE_VERSION = 5
BACKEND_STATE_VERSION = 4
SUPPORTED_STATE_VERSIONS = frozenset({1, 2, 3, 4, CURRENT_STATE_VERSION})


@dataclass(frozen=True)
class ServerState:
    project: str
    pid: int
    port: int
    url: str
    context: str
    started_at: float
    process_identity: str | None = None
    mcp_session_id: str | None = None
    mcp_protocol_version: str | None = None
    language_backend: str | None = None
    language_backend_override: str | None = None
    version: int = CURRENT_STATE_VERSION
    agent_interface: str | None = "tools"
    serena_session_id: str | None = None
    serena_session_parameter: str | None = None

    @property
    def has_cached_session(self) -> bool:
        return bool(self.mcp_session_id and self.mcp_protocol_version)

    @classmethod
    def load(cls, path: Path) -> ServerState | None:
        for attempt in range(3):
            try:
                text = path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                return None
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
        try:
            data = json.loads(text)
            if not isinstance(data, dict) or "version" not in data:
                return None
            # Older releases never recorded the interface. Do not assume Tools.
            data.setdefault("agent_interface", None)
            state = cls(**data)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not (
            type(state.project) is str
            and type(state.pid) is int
            and type(state.port) is int
            and type(state.url) is str
            and type(state.context) is str
            and type(state.started_at) in {int, float}
            and (state.process_identity is None or type(state.process_identity) is str)
            and (state.mcp_session_id is None or type(state.mcp_session_id) is str)
            and (state.mcp_protocol_version is None or type(state.mcp_protocol_version) is str)
            and (
                state.language_backend is None
                or (type(state.language_backend) is str and state.language_backend in {"LSP", "JetBrains"})
            )
            and (
                state.language_backend_override is None
                or (
                    type(state.language_backend_override) is str
                    and state.language_backend_override in {"LSP", "JetBrains"}
                )
            )
            and (
                state.agent_interface is None
                or (type(state.agent_interface) is str and state.agent_interface in ("tools", "REPL"))
            )
            and (
                (state.serena_session_id is None and state.serena_session_parameter is None)
                or (
                    state.agent_interface == "REPL"
                    and type(state.serena_session_id) is str
                    and bool(state.serena_session_id)
                    and type(state.serena_session_parameter) is str
                    and state.serena_session_parameter in {"session", "session_id"}
                )
            )
            and type(state.version) is int
        ):
            return None
        return state

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(f".tmp-{os.getpid()}")
        data = asdict(self)
        if self.agent_interface != "REPL":
            # Keep the existing Tools state format readable by v0.1.5.
            data.pop("serena_session_id")
            data.pop("serena_session_parameter")
        temp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        try:
            for attempt in range(3):
                try:
                    os.replace(temp, path)
                    return
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.05)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass


def remove_state(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
