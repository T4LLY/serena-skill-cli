from pathlib import Path

from serena_skill_cli.mcp_client import MCPSessionInfo
from serena_skill_cli.state import ServerState


class FakeClient:
    def __init__(self, tool_names: list[str] | None = None):
        self.ready_calls = 0
        self.tool_calls = 0
        self.initialize_calls = 0
        self.list_calls = 0
        self.last_session = None
        self.last_timeout = None
        self.tool_names = tool_names or ["find_symbol"]

    async def initialize_session(self, _url, **_kwargs):
        self.initialize_calls += 1
        return MCPSessionInfo("session-new", "2025-06-18")

    async def is_ready(self, _url, **kwargs):
        self.ready_calls += 1
        self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
        return True

    async def call_tool(self, _url, tool, arguments, **kwargs):
        self.tool_calls += 1
        self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
        self.last_timeout = kwargs.get("timeout")
        return {"tool": tool, "arguments": arguments}

    async def list_tools(self, _url, **kwargs):
        self.list_calls += 1
        self.last_session = (kwargs.get("session_id"), kwargs.get("protocol_version"))
        self.last_timeout = kwargs.get("timeout")
        return list(self.tool_names)


def cached_state(
    project: Path,
    *,
    pid: int = 123,
    session: str = "session-old",
    language_backend: str | None = "LSP",
    language_backend_override: str | None = None,
) -> ServerState:
    return ServerState(
        project=str(project.resolve()),
        pid=pid,
        port=19400,
        url="http://127.0.0.1:19400/mcp",
        context="ide",
        started_at=1.0,
        process_identity=f"proc-{pid}",
        mcp_session_id=session,
        mcp_protocol_version="2025-06-18",
        language_backend=language_backend,
        language_backend_override=language_backend_override,
    )
