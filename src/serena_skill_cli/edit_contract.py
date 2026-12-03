"""Input checks shared by the high-level Tools and REPL edit contracts."""
from __future__ import annotations

from typing import Any

_SYMBOL_KEYS = {
    "rename_symbol": "name_path",
    "safe_delete_symbol": "name_path_pattern",
    "replace_symbol_body": "name_path",
    "insert_before_symbol": "name_path",
    "insert_after_symbol": "name_path",
}


def validate_symbol_edit(tool: str, arguments: dict[str, Any]) -> None:
    key = _SYMBOL_KEYS.get(tool)
    if key is None:
        return
    name = arguments.get(key)
    if not isinstance(name, str) or not name.replace("/", "").strip():
        raise ValueError("Symbol edit requires a nonempty symbol name")
    path = arguments.get("relative_path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Symbol edit requires a nonempty relative path")
    if tool == "rename_symbol":
        new_name = arguments.get("new_name")
        if not isinstance(new_name, str) or not new_name.strip():
            raise ValueError("Symbol rename requires a nonempty new name")
