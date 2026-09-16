import json

import pytest

from serena_skill_cli import __version__
from serena_skill_cli.cli import build_parser, main


def test_parser_maps_symbol_find():
    ns = build_parser().parse_args(["symbol", "find", "Foo", "--path", "src/Foo.cs", "--body"])
    tool, args = ns.mapper(ns)
    assert tool == "find_symbol"
    assert args["include_body"] is True


def test_parser_maps_rename():
    ns = build_parser().parse_args(["edit", "rename", "Foo/bar", "baz", "--path", "src/Foo.cs"])
    tool, args = ns.mapper(ns)
    assert tool == "rename_symbol"
    assert args["new_name"] == "baz"


def test_parser_has_longer_startup_timeout_than_operation_timeout():
    ns = build_parser().parse_args(["server", "status"])
    assert ns.timeout == 30.0
    assert ns.startup_timeout == 120.0


def test_server_status_probe_is_opt_in():
    ns = build_parser().parse_args(["server", "status"])
    assert ns.probe is False
    ns = build_parser().parse_args(["server", "status", "--probe"])
    assert ns.probe is True


def test_default_context_uses_current_generic_ide_context():
    ns = build_parser().parse_args(["server", "status"])
    assert ns.context == "ide"


def test_parser_accepts_upstream_language_backend_override():
    ns = build_parser().parse_args(["--language-backend", "JetBrains", "server", "status"])

    assert ns.language_backend == "JetBrains"


def test_parser_leaves_language_backend_to_serena_by_default():
    ns = build_parser().parse_args(["server", "status"])

    assert ns.language_backend is None


def test_tool_call_reports_invalid_args_json_cleanly(tmp_path, capsys):
    rc = main(["--project", str(tmp_path), "tool", "call", "find_symbol", "--args-json", "{"])

    assert rc == 1
    error = capsys.readouterr().err
    assert '"error_type":"ValueError"' in error
    assert '"ok"' not in error
    assert "--args-json must be valid JSON:" in error


def test_cli_argument_errors_are_json(capsys):
    rc = main(["server"])

    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["error_type"] == "CLIUsageError"
    assert "server_command" in error["error"]


def test_removed_skill_command_is_rejected_as_usage_error(capsys):
    rc = main(["skill", "install"])

    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    error = json.loads(captured.err)
    assert error["error_type"] == "CLIUsageError"
    assert "invalid choice: 'skill'" in error["error"]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--help"], "usage: serena-cli"),
        (["--version"], __version__),
    ],
)
def test_help_and_version_remain_plain_text(argv, expected, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(argv)

    captured = capsys.readouterr()
    assert exc_info.value.code == 0
    assert expected in captured.out
    assert not captured.out.lstrip().startswith("{")
    assert captured.err == ""
