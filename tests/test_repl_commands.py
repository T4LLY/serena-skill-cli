import ast
import json

import pytest
from test_repl_adapter import setup_repl

from serena_skill_cli.cli import build_parser, main
from serena_skill_cli.errors import MCPCallError, ReplSessionLostError, SerenaToolError, ToolUnavailableError
from serena_skill_cli.mcp_client import _normalize_result
from serena_skill_cli.repl_commands import build_wrapped_cell, decode_wrapped_result
from serena_skill_cli.tools import adapt_tool_call


def mapped(argv):
    ns = build_parser().parse_args(argv)
    return ns.mapper(ns)


def inspect_cell(cell):
    tree = ast.parse(cell, mode="eval")
    envelope = tree.body.args[0]
    assert isinstance(envelope, ast.Dict)
    call = envelope.values[0]
    rendered = isinstance(call.func, ast.Attribute) and call.func.attr == "represent"
    if rendered:
        call = call.func.value
    assert isinstance(call, ast.Call)
    assert len(call.keywords) == 1 and call.keywords[0].arg is None
    return ast.unparse(call.func), ast.literal_eval(call.keywords[0].value), rendered


@pytest.mark.parametrize(("argv", "lsp", "jb", "lsp_repr", "jb_repr"), [
    (["symbol", "overview", "a.py", "--depth", "1"], "lsp.get_symbols_overview", "jb.get_symbols_overview", True, True),
    (["symbol", "find", "Foo", "--body"], "lsp.find_symbol", "jb.find_symbol", True, True),
    (
        ["symbol", "refs", "Foo", "--path", "a.py"],
        "lsp.find_referencing_symbols", "jb.find_referencing_symbols", True, True,
    ),
    (
        ["symbol", "implementations", "Foo", "--path", "a.py"],
        "lsp.find_implementations", "jb.find_implementations", True, True,
    ),
    (
        ["symbol", "declaration", "--path", "a.py", "--regex", "(Foo)"],
        "lsp.find_declaration", "jb.find_declaration", True, True,
    ),
    (["symbol", "diagnostics", "a.py"], "lsp.get_diagnostics_for_file", None, True, False),
    (["edit", "rename", "Foo", "Bar", "--path", "a.py"], "lsp.rename_symbol", "jb.rename", False, True),
    (["edit", "safe-delete", "Foo", "--path", "a.py"], "lsp.safe_delete_symbol", "jb.safe_delete", False, True),
    (
        ["edit", "replace-body", "Foo", "--path", "a.py", "--content", "new"],
        "edit.replace_symbol_body", "edit.replace_symbol_body", False, False,
    ),
    (
        ["edit", "insert-before", "Foo", "--path", "a.py", "--content", "new"],
        "edit.insert_before_symbol", "edit.insert_before_symbol", False, False,
    ),
    (
        ["edit", "insert-after", "Foo", "--path", "a.py", "--content", "new"],
        "edit.insert_after_symbol", "edit.insert_after_symbol", False, False,
    ),
])
def test_all_wrappers(argv, lsp, jb, lsp_repr, jb_repr):
    tool, args = mapped(argv)
    for backend, method, rendered in (("LSP", lsp, lsp_repr), ("JetBrains", jb, jb_repr)):
        if method is None:
            with pytest.raises(ValueError, match="no contract-equivalent"):
                build_wrapped_cell(tool, args, backend)
            continue
        actual, passed, actual_rendered = inspect_cell(build_wrapped_cell(tool, args, backend))
        _, expected = adapt_tool_call(tool, args, backend)
        if method == "jb.safe_delete":
            expected = dict(expected, delete_even_if_used=False, propagate=False)
        assert (actual, passed, actual_rendered) == (f"s.{method}", expected, rendered)


def test_arguments_remain_literals():
    text = "日本語\n'\"\\\n}); __import__('os').system('unwanted') #"
    tool, args = mapped(["edit", "replace-body", "Foo", "--path", "a.py", "--content", text])
    cell = build_wrapped_cell(tool, args, "LSP")
    assert inspect_cell(cell)[1] == args
    assert len(ast.parse(cell).body) == 1


def test_repl_rejects_unsupported_and_unknown_backend():
    tool, args = mapped(["symbol", "find", "Foo", "--substring"])
    with pytest.raises(ValueError, match="LSP-only"):
        build_wrapped_cell(tool, args, "JetBrains")
    with pytest.raises(ToolUnavailableError, match="language backend"):
        build_wrapped_cell(tool, args, None)
    tool, args = mapped(["symbol", "find", "*", "--path", "a.py"])
    with pytest.raises(ToolUnavailableError, match="Wildcard-only"):
        build_wrapped_cell(tool, args, "JetBrains")
    with pytest.raises(ToolUnavailableError, match="No REPL equivalent"):
        build_wrapped_cell("arbitrary_tool", {}, "LSP")


@pytest.mark.parametrize("text", ['{"Foo": 1}', "OK", "null", "ValueError: literal result"])
@pytest.mark.parametrize("structured", [True, False])
def test_result_matches_classic_mcp_normalization(text, structured):
    def response(value):
        if structured:
            return {"structuredContent": {"result": value}}
        return {"content": [{"type": "text", "text": value}]}

    envelope = json.dumps({"__serena_skill_cli_wrapped_result": text})
    assert decode_wrapped_result(_normalize_result(response(envelope))) == _normalize_result(response(text))


@pytest.mark.parametrize("result", ["AttributeError: disabled", {"result": "ValueError: bad symbol"}, {}, 42])
def test_error_is_not_returned_as_success(result):
    with pytest.raises(SerenaToolError):
        decode_wrapped_result(result)


@pytest.mark.asyncio
async def test_wrapped_calls_use_effective_backend_and_do_not_replay(tmp_path, monkeypatch):
    service, state = await setup_repl(tmp_path, monkeypatch, backend="jb")
    original = service.client.call_tool
    wrapped_calls = []
    should_fail = False

    async def call(*args, **kwargs):
        code = args[2].get("code", "")
        if code.startswith("__import__('json').dumps("):
            wrapped_calls.append(code)
            assert args[2][state.serena_session_parameter] == state.serena_session_id
            assert kwargs["unwrap_string_result"] is False
            if should_fail:
                raise MCPCallError("unknown result")
            return {"result": json.dumps({"__serena_skill_cli_wrapped_result": "OK"})}
        return await original(*args, **kwargs)

    monkeypatch.setattr(service.client, "call_tool", call)
    tool, arguments = mapped(["edit", "rename", "Foo", "Bar", "--path", "a.py"])
    assert await service.call_wrapped_tool(tool, arguments) == {"result": "OK"}
    assert inspect_cell(wrapped_calls[0])[0] == "s.jb.rename"
    should_fail = True
    with pytest.raises(MCPCallError, match="unknown result"):
        await service.call_wrapped_tool(tool, arguments)
    assert len(wrapped_calls) == 2
    service.client.namespaces.clear()
    with pytest.raises(ReplSessionLostError, match="cell not executed"):
        await service.call_wrapped_tool(tool, arguments)
    assert len(wrapped_calls) == 2


@pytest.mark.parametrize("interface", [None, "tools", "REPL"])
def test_cli_dispatch_and_output(tmp_path, monkeypatch, capsys, interface):
    calls = []

    class Tools:
        def __init__(self, *args, **kwargs):
            calls.append(type(self).__name__)

        async def call_wrapped_tool(self, tool, args, *, retry_safe=False):
            calls.append((tool, args, retry_safe))
            return {"result": "test"}

    class Repl(Tools):
        pass

    monkeypatch.setattr("serena_skill_cli.cli.SerenaService", Tools)
    monkeypatch.setattr("serena_skill_cli.cli.ReplService", Repl)
    argv = ["--project", str(tmp_path)]
    if interface:
        argv += ["--agent-interface", interface]
    assert main([*argv, "symbol", "find", "Foo"]) == 0
    assert calls[0] == ("Repl" if interface == "REPL" else "Tools")
    assert calls[1][0] == "find_symbol"
    assert calls[1][2] is True
    assert json.loads(capsys.readouterr().out) == {"result": "test"}
