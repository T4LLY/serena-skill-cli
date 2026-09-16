import argparse
from pathlib import Path

import pytest

from serena_skill_cli.tools import declaration_args, edit_args, find_args, refs_args


def ns(**kwargs):
    return argparse.Namespace(**kwargs)


def test_find_mapping_matches_serena_public_arguments():
    tool, args = find_args(
        ns(
            name="Foo/bar",
            depth=1,
            path="src/Foo.cs",
            body=True,
            info=False,
            include_kind=None,
            exclude_kind=None,
            substring=False,
            max_matches=1,
            max_chars=5000,
        )
    )
    assert tool == "find_symbol"
    assert args["name_path_pattern"] == "Foo/bar"
    assert args["relative_path"] == "src/Foo.cs"
    assert args["include_body"] is True


def test_refs_requires_defining_path_mapping():
    tool, args = refs_args(ns(name="Foo/bar", path="src/Foo.cs", include_kind=None, exclude_kind=None, max_chars=-1))
    assert tool == "find_referencing_symbols"
    assert args["name_path"] == "Foo/bar"
    assert args["relative_path"] == "src/Foo.cs"


def test_multiline_edit_reads_content_file(tmp_path: Path):
    content = tmp_path / "body.txt"
    content.write_text("def x():\n    return 1\n", encoding="utf-8")
    tool, args = edit_args(ns(edit_command="replace-body", name="x", path="a.py", content=None, content_file=content))
    assert tool == "replace_symbol_body"
    assert args["body"] == "def x():\n    return 1\n"


def test_content_file_strips_utf8_bom(tmp_path: Path):
    content = tmp_path / "body.txt"
    content.write_bytes(b"\xef\xbb\xbfdef x():\n    return 1\n")

    _, args = edit_args(ns(edit_command="replace-body", name="x", path="a.py", content=None, content_file=content))

    assert args["body"] == "def x():\n    return 1\n"


def test_content_file_rejects_undecodable_bytes(tmp_path: Path):
    content = tmp_path / "body.txt"
    content.write_bytes(b"def x():\n\xff\n")

    with pytest.raises(ValueError, match="--content-file must contain valid UTF-8 text"):
        edit_args(ns(edit_command="replace-body", name="x", path="a.py", content=None, content_file=content))


def test_declaration_regex_requires_exactly_one_capture_group():
    with pytest.raises(ValueError, match="exactly one capture group"):
        declaration_args(ns(path="a.py", regex="Foo", within=None, body=False, info=False))
    with pytest.raises(ValueError, match="exactly one capture group"):
        declaration_args(ns(path="a.py", regex="(Foo)(Bar)", within=None, body=False, info=False))


def test_declaration_regex_accepts_one_capture_group():
    tool, args = declaration_args(ns(path="a.py", regex=r"def (foo)\(", within=None, body=False, info=False))
    assert tool == "find_declaration"
    assert args["regex"] == r"def (foo)\("


def test_jetbrains_find_mapping_uses_backend_specific_tool_and_contract():
    from serena_skill_cli.tools import adapt_tool_call

    tool, args = adapt_tool_call(
        "find_symbol",
        {
            "name_path_pattern": "Foo/bar",
            "depth": 1,
            "relative_path": "src/Foo.cs",
            "include_body": False,
            "include_info": True,
            "include_kinds": [],
            "exclude_kinds": [],
            "substring_matching": False,
            "max_matches": 2,
            "max_answer_chars": 5000,
        },
        "JetBrains",
    )

    assert tool == "jet_brains_find_symbol"
    assert args == {
        "name_path_pattern": "Foo/bar",
        "depth": 1,
        "relative_path": "src/Foo.cs",
        "include_body": False,
        "include_info": True,
        "max_matches": 2,
        "max_answer_chars": 5000,
    }


def test_jetbrains_rejects_lsp_only_find_filters():
    from serena_skill_cli.tools import adapt_tool_call

    with pytest.raises(ValueError, match="--include-kind is LSP-only"):
        adapt_tool_call(
            "find_symbol",
            {
                "include_kinds": [12],
                "exclude_kinds": [],
                "substring_matching": False,
            },
            "JetBrains",
        )

    with pytest.raises(ValueError, match="--substring is LSP-only"):
        adapt_tool_call(
            "find_symbol",
            {
                "include_kinds": [],
                "exclude_kinds": [],
                "substring_matching": True,
            },
            "JetBrains",
        )


def test_jetbrains_rename_and_safe_delete_argument_mapping():
    from serena_skill_cli.tools import adapt_tool_call

    rename_tool, rename_args = adapt_tool_call(
        "rename_symbol",
        {"name_path": "Foo/bar", "relative_path": "Foo.cs", "new_name": "baz"},
        "JetBrains",
    )
    delete_tool, delete_args = adapt_tool_call(
        "safe_delete_symbol",
        {"name_path_pattern": "Foo/bar", "relative_path": "Foo.cs"},
        "JetBrains",
    )

    assert rename_tool == "jet_brains_rename"
    assert rename_args["name_path"] == "Foo/bar"
    assert delete_tool == "jet_brains_safe_delete"
    assert delete_args == {"name_path": "Foo/bar", "relative_path": "Foo.cs"}


def test_jetbrains_diagnostics_requires_explicit_optional_tool_call():
    from serena_skill_cli.tools import adapt_tool_call

    with pytest.raises(ValueError, match="jet_brains_run_inspections"):
        adapt_tool_call("get_diagnostics_for_file", {"relative_path": "Foo.cs"}, "JetBrains")


def test_backend_inference_uses_advertised_replacement_tools():
    from serena_skill_cli.tools import infer_language_backend

    assert infer_language_backend(["jet_brains_find_symbol", "replace_symbol_body"]) == "JetBrains"
    assert infer_language_backend(["find_symbol", "replace_symbol_body"]) == "LSP"
    with pytest.raises(ValueError) as exc_info:
        infer_language_backend(["replace_symbol_body"])

    message = str(exc_info.value)
    assert "the effective backend follows Serena's advertised tools" in message
    assert "`serena-cli server status`" in message
    assert "`serena-cli tool list`" in message
    assert "Serena project/global `language_backend` configuration" in message
    assert "--language-backend" not in message
