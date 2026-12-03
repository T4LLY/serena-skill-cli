from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Never

from . import __version__
from .output import render
from .project import resolve_project
from .repl_adapter import ReplService
from .service import SerenaService
from .tools import (
    LANGUAGE_BACKENDS,
    declaration_args,
    diagnostics_args,
    edit_args,
    find_args,
    implementations_args,
    overview_args,
    refs_args,
)


class CLIUsageError(Exception):
    """Raised when argparse rejects the command line."""


class JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise CLIUsageError(message)


def _common_symbol_filters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--include-kind", type=int, action="append")
    parser.add_argument("--exclude-kind", type=int, action="append")
    parser.add_argument("--max-chars", type=int, default=-1)


def build_parser() -> argparse.ArgumentParser:
    parser = JSONArgumentParser(
        prog="serena-cli", description="Token-light CLI facade over a project-local Serena MCP server."
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--project", help="Project root. Defaults to nearest .serena/project.yml or .git ancestor.")
    parser.add_argument("--context", default="ide", help="Serena context passed to start-mcp-server.")
    parser.add_argument(
        "--language-backend",
        choices=LANGUAGE_BACKENDS,
        help=(
            "Pass a per-instance backend selection to Serena. "
            "A project-level language_backend may still take precedence."
        ),
    )
    parser.add_argument(
        "--agent-interface", choices=("tools", "REPL"),
        help="Select the interface for symbol, edit and server commands. repl exec selects REPL automatically.",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Timeout for one MCP operation.")
    parser.add_argument("--startup-timeout", type=float, default=120.0, help="Timeout for initial Serena/LSP startup.")
    parser.add_argument("--serena-command", help="Command used to launch Serena; env: SERENA_SKILL_SERENA_COMMAND.")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    sub = parser.add_subparsers(dest="command", required=True)

    symbol = sub.add_parser("symbol", help="Semantic read operations.")
    sym = symbol.add_subparsers(dest="symbol_command", required=True)

    p = sym.add_parser("overview")
    p.add_argument("path")
    p.add_argument("--depth", type=int, default=-1)
    p.add_argument("--max-chars", type=int, default=-1)
    p.set_defaults(mapper=overview_args)

    p = sym.add_parser("find")
    p.add_argument("name")
    p.add_argument("--path")
    p.add_argument("--depth", type=int, default=0)
    p.add_argument("--body", action="store_true")
    p.add_argument("--info", action="store_true")
    p.add_argument("--substring", action="store_true")
    p.add_argument("--max-matches", type=int, default=-1)
    _common_symbol_filters(p)
    p.set_defaults(mapper=find_args)

    p = sym.add_parser("refs")
    p.add_argument("name")
    p.add_argument("--path", required=True)
    _common_symbol_filters(p)
    p.set_defaults(mapper=refs_args)

    p = sym.add_parser("implementations")
    p.add_argument("name")
    p.add_argument("--path", required=True)
    p.add_argument("--info", action="store_true")
    _common_symbol_filters(p)
    p.set_defaults(mapper=implementations_args)

    p = sym.add_parser("declaration")
    p.add_argument("--path", required=True)
    p.add_argument("--regex", required=True, help="Regex with exactly one capture group around the target symbol.")
    p.add_argument("--within", help="Optional containing symbol name path.")
    p.add_argument("--body", action="store_true")
    p.add_argument("--info", action="store_true")
    p.set_defaults(mapper=declaration_args)

    p = sym.add_parser("diagnostics")
    p.add_argument("path")
    p.add_argument("--start-line", type=int, default=0)
    p.add_argument("--end-line", type=int, default=-1)
    p.add_argument("--min-severity", type=int, choices=(1, 2, 3, 4), default=4)
    p.add_argument("--max-chars", type=int, default=-1)
    p.set_defaults(mapper=diagnostics_args)

    edit = sub.add_parser("edit", help="Semantic edit/refactor operations.")
    edits = edit.add_subparsers(dest="edit_command", required=True)
    p = edits.add_parser("rename")
    p.add_argument("name")
    p.add_argument("new_name")
    p.add_argument("--path", required=True)
    p.set_defaults(mapper=edit_args)
    p = edits.add_parser("safe-delete")
    p.add_argument("name")
    p.add_argument("--path", required=True)
    p.set_defaults(mapper=edit_args)
    for name in ("replace-body", "insert-before", "insert-after"):
        p = edits.add_parser(name)
        p.add_argument("name")
        p.add_argument("--path", required=True)
        body = p.add_mutually_exclusive_group(required=True)
        body.add_argument("--content")
        body.add_argument("--content-file", type=Path)
        p.set_defaults(mapper=edit_args)

    tool = sub.add_parser("tool", help="Escape hatch for Serena tools not wrapped by this CLI.")
    tools = tool.add_subparsers(dest="tool_command", required=True)
    tools.add_parser("list")
    p = tools.add_parser("info", help="Return the advertised contract of one tool.")
    p.add_argument("name")
    p = tools.add_parser("call")
    p.add_argument("name")
    p.add_argument("--args-json", default="{}", help="JSON object passed as tool arguments.")

    repl = sub.add_parser("repl", help="Execute Python code in Serena 2.x REPL.")
    repl_sub = repl.add_subparsers(dest="repl_command", required=True)
    p = repl_sub.add_parser("exec")
    code = p.add_mutually_exclusive_group(required=True)
    code.add_argument("--code")
    code.add_argument("--file", type=Path)

    server = sub.add_parser("server", help="Manage the per-project Serena server.")
    servers = server.add_subparsers(dest="server_command", required=True)
    servers.add_parser("start")
    p = servers.add_parser("status")
    p.add_argument(
        "--probe", action="store_true", help="Perform a real MCP request instead of local PID/port checks only."
    )
    servers.add_parser("stop")
    servers.add_parser("restart")
    p = servers.add_parser("logs")
    p.add_argument("--lines", type=int, default=80)

    return parser


async def _run_async(ns) -> object:
    project = resolve_project(ns.project)
    interface = ns.agent_interface or ("REPL" if ns.command == "repl" else "tools")
    if ns.command == "repl" and interface != "REPL":
        raise ValueError("repl exec requires the REPL interface")
    if interface == "REPL" and ns.command == "tool":
        raise ValueError("tool list/info/call requires the Tools interface; use repl exec for REPL APIs")
    service_class = ReplService if interface == "REPL" else SerenaService
    service = service_class(
        project,
        context=ns.context,
        timeout=ns.timeout,
        startup_timeout=ns.startup_timeout,
        serena_command=ns.serena_command,
        language_backend=ns.language_backend,
    )

    if ns.command == "repl":
        assert isinstance(service, ReplService)
        code = ns.code if ns.code is not None else ns.file.read_text(encoding="utf-8-sig")
        return await service.execute(code)

    if ns.command == "server":
        if ns.server_command == "status":
            return await service.status(probe=ns.probe)
        if ns.server_command == "stop":
            await asyncio.to_thread(service.stop)
            return {"stopped": True}
        if ns.server_command == "restart":
            if isinstance(service, ReplService):
                state = await service.repl_lifecycle(restart=True)
                return {"pid": state.pid, "url": state.url, "language_backend": state.language_backend}
            state, language_backend = await service._server_lifecycle(restart=True)
            return {"pid": state.pid, "url": state.url, "language_backend": language_backend}
        if ns.server_command == "logs":
            return service.log_tail(ns.lines)
        if isinstance(service, ReplService):
            state = await service.repl_lifecycle()
            return {"pid": state.pid, "url": state.url, "language_backend": state.language_backend}
        state, language_backend = await service._server_lifecycle()
        return {"pid": state.pid, "url": state.url, "language_backend": language_backend}

    if ns.command in {"symbol", "edit"}:
        tool, arguments = ns.mapper(ns)
        result = await service.call_wrapped_tool(tool, arguments, retry_safe=ns.command == "symbol")
        return result
    if ns.command == "tool":
        if ns.tool_command == "list":
            result = await service.list_tools()
            return result
        if ns.tool_command == "info":
            return await service.tool_info(ns.name)
        try:
            arguments = json.loads(ns.args_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--args-json must be valid JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise ValueError("--args-json must decode to a JSON object")
        result = await service.call_tool(ns.name, arguments, retry_safe=False)
        return result
    raise AssertionError(f"Unhandled command: {ns.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        ns = parser.parse_args(argv)
    except CLIUsageError as exc:
        print(render({"error": str(exc), "error_type": type(exc).__name__}), file=sys.stderr)
        return 2
    try:
        data = asyncio.run(_run_async(ns))
        print(render(data, pretty=ns.pretty))
        return 0
    except KeyboardInterrupt:
        print(render({"error": "Interrupted"}, pretty=getattr(ns, "pretty", False)), file=sys.stderr)
        return 130
    except BaseException as exc:
        if not isinstance(exc, Exception):
            raise
        print(
            render({"error": str(exc), "error_type": type(exc).__name__}, pretty=getattr(ns, "pretty", False)),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
