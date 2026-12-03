"""Translate the high-level CLI contract to Serena 2.x's public REPL facades."""
from __future__ import annotations

import json
from typing import Any

from .errors import SerenaToolError, ToolUnavailableError
from .tools import BACKEND_INDEPENDENT_TOOLS, adapt_tool_call

_RESULT = "__serena_skill_cli_wrapped_result"
_LSP_READ = frozenset({
    "get_symbols_overview", "find_symbol", "find_referencing_symbols",
    "find_implementations", "find_declaration", "get_diagnostics_for_file",
})
_JB_METHODS = {
    "jet_brains_get_symbols_overview": "get_symbols_overview",
    "jet_brains_find_symbol": "find_symbol",
    "jet_brains_find_referencing_symbols": "find_referencing_symbols",
    "jet_brains_find_implementations": "find_implementations",
    "jet_brains_find_declaration": "find_declaration",
    "jet_brains_rename": "rename",
    "jet_brains_safe_delete": "safe_delete",
}


def build_wrapped_cell(tool: str, arguments: dict[str, Any], backend: str | None) -> str:
    """Produce an expression only; do not bind names in the user's REPL namespace."""
    if tool in BACKEND_INDEPENDENT_TOOLS:
        facade, method, args, represent = "edit", tool, dict(arguments), False
    else:
        if backend is None:
            raise ToolUnavailableError("Could not identify the REPL language backend; use the Tools interface")
        adapted, args = adapt_tool_call(tool, arguments, backend)
        args = dict(args)
        if backend == "LSP" and adapted in _LSP_READ | {"rename_symbol", "safe_delete_symbol"}:
            facade, method, represent = "lsp", adapted, adapted in _LSP_READ
        elif backend == "JetBrains" and adapted in _JB_METHODS:
            facade, method, represent = "jb", _JB_METHODS[adapted], True
        else:
            raise ToolUnavailableError(f"No REPL equivalent for {tool}; use --agent-interface tools")

    # The classic wrappers unescape HTML brackets on these particular inputs.
    # Do not alter the actual body of an edit.
    keys: tuple[str, ...] = ()
    if facade == "jb" and method in {
        "find_symbol", "get_symbols_overview", "find_referencing_symbols", "find_declaration", "safe_delete",
    }:
        keys = ("relative_path", "name_path_pattern", "regex")
    elif facade == "lsp" and method == "find_declaration":
        keys = ("relative_path", "regex")
    for key in keys:
        value = args.get(key)
        if isinstance(value, str):
            args[key] = value.replace("&lt;", "<").replace("&gt;", ">")

    if (
        facade == "jb" and method == "find_symbol"
        and not args["name_path_pattern"].replace("*", "").replace("/", "")
    ):
        # The classic tool additionally implements a file-overview fallback;
        # the facade does not. Never silently change the query's semantics.
        raise ToolUnavailableError("Wildcard-only JetBrains search requires Tools; use --agent-interface tools")
    if facade == "jb" and method == "safe_delete":
        # Explicitly keep safe mode even if upstream defaults change.
        if not args.get("name_path"):
            raise ValueError("JetBrains safe-delete requires a nonempty symbol name")
        args.update(delete_even_if_used=False, propagate=False)

    # ascii() creates Python literals, including escaped quotes, newlines and
    # Unicode. The method/facade names above come exclusively from the allowlist.
    expression = f"s.{facade}.{method}(**{args!a})"
    if represent:
        expression += ".represent()"
    return f"__import__('json').dumps({{{_RESULT!r}: {expression}}})"


def decode_wrapped_result(value: object) -> object:
    """Restore the classic tool result shape, without treating Python errors as success."""
    structured = False
    payload = value
    if isinstance(value, dict) and set(value) == {"result"} and isinstance(value["result"], str):
        structured = True
        payload = value["result"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            raise SerenaToolError(f"REPL operation failed: {payload}") from None
    if not isinstance(payload, dict) or set(payload) != {_RESULT} or not isinstance(payload[_RESULT], str):
        raise SerenaToolError("REPL operation did not return its expected result; it was not replayed")
    text = payload[_RESULT]
    if structured:
        return {"result": text}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text
