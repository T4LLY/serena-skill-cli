class SerenaSkillError(RuntimeError):
    """Base error presented by the CLI."""


class ProjectNotFoundError(SerenaSkillError):
    pass


class ServerStartError(SerenaSkillError):
    pass


class MCPConnectionError(SerenaSkillError):
    pass


class MCPSessionExpiredError(MCPConnectionError):
    """The server definitively rejected the cached MCP session ID."""


class MCPCallError(SerenaSkillError):
    """A request had started, so retrying a mutating tool may be unsafe."""


class SerenaToolError(SerenaSkillError):
    pass


class ReplSessionLostError(SerenaSkillError):
    """The previous REPL namespace is no longer available."""


class ToolUnavailableError(SerenaSkillError):
    pass
