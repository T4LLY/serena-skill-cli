from __future__ import annotations

import re
from typing import Any

from .edit_contract import validate_symbol_edit

LANGUAGE_BACKENDS = ("LSP", "JetBrains")
BACKEND_INDEPENDENT_TOOLS = frozenset({"replace_symbol_body", "insert_before_symbol", "insert_after_symbol"})

_JETBRAINS_TOOL_NAMES = {
    "jet_brains_find_symbol",
    "jet_brains_get_symbols_overview",
    "jet_brains_find_referencing_symbols",
    "jet_brains_find_implementations",
    "jet_brains_find_declaration",
    "jet_brains_rename",
    "jet_brains_safe_delete",
}
_LSP_TOOL_NAMES = {
    "find_symbol",
    "get_symbols_overview",
    "find_referencing_symbols",
    "find_implementations",
    "find_declaration",
    "rename_symbol",
    "safe_delete_symbol",
}


def overview_args(ns) -> tuple[str, dict[str, Any]]:
    return "get_symbols_overview", {"relative_path": ns.path, "depth": ns.depth, "max_answer_chars": ns.max_chars}


def find_args(ns) -> tuple[str, dict[str, Any]]:
    return "find_symbol", {
        "name_path_pattern": ns.name,
        "depth": ns.depth,
        "relative_path": ns.path or "",
        "include_body": ns.body,
        "include_info": ns.info,
        "include_kinds": ns.include_kind or [],
        "exclude_kinds": ns.exclude_kind or [],
        "substring_matching": ns.substring,
        "max_matches": ns.max_matches,
        "max_answer_chars": ns.max_chars,
    }


def refs_args(ns) -> tuple[str, dict[str, Any]]:
    return "find_referencing_symbols", {
        "name_path": ns.name,
        "relative_path": ns.path,
        "include_kinds": ns.include_kind or [],
        "exclude_kinds": ns.exclude_kind or [],
        "max_answer_chars": ns.max_chars,
    }


def implementations_args(ns) -> tuple[str, dict[str, Any]]:
    return "find_implementations", {
        "name_path": ns.name,
        "relative_path": ns.path,
        "include_info": ns.info,
        "include_kinds": ns.include_kind or [],
        "exclude_kinds": ns.exclude_kind or [],
        "max_answer_chars": ns.max_chars,
    }


def declaration_args(ns) -> tuple[str, dict[str, Any]]:
    try:
        groups = re.compile(ns.regex).groups
    except re.error as exc:
        raise ValueError(f"--regex is not a valid regular expression: {exc}") from exc
    if groups != 1:
        raise ValueError(f"--regex must contain exactly one capture group; found {groups}")
    return "find_declaration", {
        "relative_path": ns.path,
        "regex": ns.regex,
        "containing_symbol_name_path": ns.within,
        "include_body": ns.body,
        "include_info": ns.info,
    }


def diagnostics_args(ns) -> tuple[str, dict[str, Any]]:
    return "get_diagnostics_for_file", {
        "relative_path": ns.path,
        "start_line": ns.start_line,
        "end_line": ns.end_line,
        "min_severity": ns.min_severity,
        "max_answer_chars": ns.max_chars,
    }


def edit_args(ns) -> tuple[str, dict[str, Any]]:
    if ns.edit_command == "rename":
        tool = "rename_symbol"
        args = {"name_path": ns.name, "relative_path": ns.path, "new_name": ns.new_name}
    elif ns.edit_command == "safe-delete":
        tool = "safe_delete_symbol"
        args = {"name_path_pattern": ns.name, "relative_path": ns.path}
    else:
        mapping = {
            "replace-body": "replace_symbol_body",
            "insert-before": "insert_before_symbol",
            "insert-after": "insert_after_symbol",
        }
        tool = mapping[ns.edit_command]
        args = {"name_path": ns.name, "relative_path": ns.path, "body": _read_body(ns)}
    validate_symbol_edit(tool, args)
    return tool, args


def infer_language_backend(tool_names: list[str]) -> str:
    names = set(tool_names)
    if names & _JETBRAINS_TOOL_NAMES:
        return "JetBrains"
    if names & _LSP_TOOL_NAMES:
        return "LSP"
    raise ValueError(
        "Could not infer Serena language backend from the advertised tools; "
        "the effective backend follows Serena's advertised tools. Check "
        "`serena-cli server status`, `serena-cli tool list`, and Serena project/global "
        "`language_backend` configuration"
    )


def adapt_tool_call(tool: str, arguments: dict[str, Any], language_backend: str) -> tuple[str, dict[str, Any]]:
    """Adapt one high-level wrapper call to Serena's active backend contract."""
    if language_backend == "LSP":
        return tool, arguments
    if language_backend != "JetBrains":
        raise ValueError(f"Unsupported Serena language backend: {language_backend}")

    args = dict(arguments)
    if tool == "get_symbols_overview":
        return "jet_brains_get_symbols_overview", args
    if tool == "find_symbol":
        _reject_nonempty(args, "include_kinds", "--include-kind")
        _reject_nonempty(args, "exclude_kinds", "--exclude-kind")
        if args.pop("substring_matching", False):
            raise ValueError(
                "--substring is LSP-only; with the JetBrains backend use '*' in the symbol name pattern instead"
            )
        args.pop("include_kinds", None)
        args.pop("exclude_kinds", None)
        if args.get("relative_path") == "":
            args["relative_path"] = None
        return "jet_brains_find_symbol", args
    if tool == "find_referencing_symbols":
        _reject_nonempty(args, "include_kinds", "--include-kind")
        _reject_nonempty(args, "exclude_kinds", "--exclude-kind")
        args.pop("include_kinds", None)
        args.pop("exclude_kinds", None)
        return "jet_brains_find_referencing_symbols", args
    if tool == "find_implementations":
        _reject_nonempty(args, "include_kinds", "--include-kind")
        _reject_nonempty(args, "exclude_kinds", "--exclude-kind")
        if args.get("include_info"):
            raise ValueError("--info is not supported by Serena's JetBrains find-implementations tool")
        if args.get("max_answer_chars", -1) != -1:
            raise ValueError("--max-chars is not supported by Serena's JetBrains find-implementations tool")
        return "jet_brains_find_implementations", {
            "name_path": args["name_path"],
            "relative_path": args["relative_path"],
        }
    if tool == "find_declaration":
        if args.get("containing_symbol_name_path"):
            raise ValueError("--within is not supported by Serena's JetBrains find-declaration tool")
        if args.get("include_info"):
            raise ValueError("--info is not supported by Serena's JetBrains find-declaration tool")
        return "jet_brains_find_declaration", {
            "relative_path": args["relative_path"],
            "regex": args["regex"],
            "include_body": args.get("include_body", False),
        }
    if tool == "get_diagnostics_for_file":
        raise ValueError(
            "symbol diagnostics has no contract-equivalent JetBrains replacement; "
            "enable/use Serena's optional jet_brains_run_inspections tool through 'tool call' instead"
        )
    if tool == "rename_symbol":
        return "jet_brains_rename", args
    if tool == "safe_delete_symbol":
        return "jet_brains_safe_delete", {
            "name_path": args["name_path_pattern"],
            "relative_path": args["relative_path"],
        }
    # Serena's replace/insert symbolic edit tools select their code editor from
    # the active backend internally, so their public names and arguments stay stable.
    return tool, args


def _reject_nonempty(arguments: dict[str, Any], key: str, option: str) -> None:
    if arguments.get(key):
        raise ValueError(f"{option} is LSP-only and is not supported by Serena's JetBrains backend")


def _read_body(ns) -> str:
    if ns.content is not None:
        return ns.content
    if ns.content_file is None:
        raise ValueError("Either --content or --content-file is required")
    try:
        return ns.content_file.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"--content-file must contain valid UTF-8 text: {exc}") from exc
