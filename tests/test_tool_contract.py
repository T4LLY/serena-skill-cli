import json
from types import SimpleNamespace

import pytest
from service_test_support import cached_state

import serena_skill_cli.server_manager as server_manager_module
from serena_skill_cli.cli import main
from serena_skill_cli.errors import ToolUnavailableError
from serena_skill_cli.mcp_client import MCPClient
from serena_skill_cli.repl_adapter import ReplService
from serena_skill_cli.repl_commands import build_wrapped_cell
from serena_skill_cli.service import SerenaService


@pytest.mark.parametrize("interface", ["tools", "REPL"])
@pytest.mark.parametrize("command", ["rename", "safe-delete", "replace-body", "insert-before", "insert-after"])
@pytest.mark.parametrize("blank", ["", " \t", "/"])
def test_invalid_edit_target_rejected_without_dispatch(tmp_path, monkeypatch, capsys, interface, command, blank):
    def unexpected(*args, **kwargs):
        pytest.fail("Invalid edit must not reach dispatch")

    monkeypatch.setattr(SerenaService, "call_wrapped_tool", unexpected)
    monkeypatch.setattr(ReplService, "call_wrapped_tool", unexpected)
    extra = ["Bar"] if command == "rename" else []
    if command.startswith(("replace", "insert")):
        extra = ["--content", "new"]
    argv = ["--project", str(tmp_path), "--agent-interface", interface, "edit", command, blank]
    assert main([*argv, *extra, "--path", "a.py"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "nonempty symbol name" in json.loads(captured.err)["error"]


@pytest.mark.parametrize("service_type", [SerenaService, ReplService])
@pytest.mark.parametrize("tool,args,message", [
    ("safe_delete_symbol", {"name_path_pattern": "", "relative_path": "a.py"}, "symbol name"),
    ("rename_symbol", {"name_path": "Foo", "relative_path": "a.py", "new_name": " "}, "new name"),
    ("insert_after_symbol", {"name_path": "Foo", "relative_path": " ", "body": "x"}, "relative path"),
])
@pytest.mark.asyncio
async def test_invalid_service_edit_never_starts_server(tmp_path, monkeypatch, service_type, tool, args, message):
    service = service_type(tmp_path)

    async def unexpected(*args, **kwargs):
        pytest.fail("Invalid edit must not reach server")

    monkeypatch.setattr(service, "_run_operation", unexpected)
    monkeypatch.setattr(service, "_ensure_server_locked", unexpected)
    with pytest.raises(ValueError, match=message):
        await service.call_wrapped_tool(tool, args)
    with pytest.raises(ValueError, match=message):
        build_wrapped_cell(tool, args, "JetBrains")


_CONTRACT = {
    "name": "target",
    "description": "An optional tool",
    "inputSchema": {"type": "object", "properties": {"relative_path": {"type": "string"}}},
    "outputSchema": {"type": "object"},
    "annotations": {"readOnlyHint": True},
}


@pytest.mark.asyncio
async def test_cached_tool_info_retains_schema_and_pagination(monkeypatch):
    client = MCPClient()
    calls = []

    async def request(_url, _session, _protocol, method, params, *, timeout=None):
        assert method == "tools/list"
        calls.append(params)
        if not params:
            return {"tools": [{"name": "first"}], "nextCursor": "second"}
        return {"tools": [_CONTRACT]}

    monkeypatch.setattr(client, "_cached_request", request)
    kwargs = {"session_id": "cached", "protocol_version": "2025-06-18"}
    assert await client.tool_info("http://localhost/mcp", "target", **kwargs) == _CONTRACT
    assert calls == [{}, {"cursor": "second"}]
    assert await client.list_tools("http://localhost/mcp", **kwargs) == ["first", "target"]
    with pytest.raises(ToolUnavailableError, match="not advertised"):
        await client.tool_info("http://localhost/mcp", "missing", **kwargs)


@pytest.mark.asyncio
async def test_sdk_tool_info_uses_serialized_mcp_aliases(monkeypatch):
    import sys
    import types

    types_module = types.ModuleType("mcp_types")
    types_module.PaginatedRequestParams = SimpleNamespace
    monkeypatch.setitem(sys.modules, "mcp_types", types_module)
    client = MCPClient()

    class Tool:
        name = "target"

        def model_dump(self, **kwargs):
            assert kwargs == {"mode": "json", "by_alias": True, "exclude_none": True}
            return _CONTRACT

    class Session:
        async def list_tools(self, *, params):
            if params is None:
                return SimpleNamespace(tools=[], next_cursor="second")
            assert params.cursor == "second"
            return SimpleNamespace(tools=[Tool()], next_cursor=None)

    async def legacy(_url, op, *, timeout=None):
        return await op(Session())

    monkeypatch.setattr(client, "_legacy_session", legacy)
    assert await client.tool_info("http://localhost/mcp", "target") == _CONTRACT
    assert await client.list_tools("http://localhost/mcp") == ["target"]


@pytest.mark.asyncio
async def test_service_tool_info_uses_cached_session(tmp_path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    service = SerenaService(tmp_path)
    cached_state(tmp_path).save(service.paths.state_file)
    monkeypatch.setattr(server_manager_module, "process_alive", lambda pid: pid == 123)
    monkeypatch.setattr(server_manager_module, "process_identity", lambda pid: "proc-123" if pid == 123 else None)
    calls = []

    async def info(url, name, **kwargs):
        calls.append((url, name, kwargs))
        return _CONTRACT

    monkeypatch.setattr(service.client, "tool_info", info)
    assert await service.tool_info("target") == _CONTRACT
    assert len(calls) == 1
    assert calls[0][1] == "target"
    assert calls[0][2]["session_id"] == "session-old"


def test_cli_tool_info_dispatch_and_missing_tool(tmp_path, monkeypatch, capsys):
    async def info(_service, name):
        if name != "target":
            raise ToolUnavailableError("not advertised")
        return _CONTRACT

    monkeypatch.setattr(SerenaService, "tool_info", info)
    args = ["--project", str(tmp_path)]
    assert main([*args, "tool", "info", "target"]) == 0
    assert json.loads(capsys.readouterr().out) == _CONTRACT
    assert main([*args, "tool", "info", "missing"]) == 1
    assert json.loads(capsys.readouterr().err)["error_type"] == "ToolUnavailableError"
    assert main([*args, "--agent-interface", "REPL", "tool", "info", "target"]) == 1
    assert "requires the Tools interface" in json.loads(capsys.readouterr().err)["error"]


@pytest.mark.parametrize("interface", ["tools", "REPL"])
def test_safe_delete_refusal_keeps_existing_output_contract(tmp_path, monkeypatch, capsys, interface):
    refusal = {"result": "Symbol has references and cannot be deleted."}

    async def call(_service, tool, arguments, *, retry_safe):
        assert tool == "safe_delete_symbol"
        assert arguments == {"name_path_pattern": "Foo", "relative_path": "a.py"}
        assert retry_safe is False
        return refusal

    monkeypatch.setattr(SerenaService, "call_wrapped_tool", call)
    monkeypatch.setattr(ReplService, "call_wrapped_tool", call)
    argv = ["--project", str(tmp_path), "--agent-interface", interface]
    assert main([*argv, "edit", "safe-delete", "Foo", "--path", "a.py"]) == 0
    assert json.loads(capsys.readouterr().out) == refusal


def test_raw_tool_call_preserves_explicit_file_target(tmp_path, monkeypatch, capsys):
    async def call(_service, name, arguments, *, retry_safe):
        assert name == "jet_brains_safe_delete"
        assert arguments == {"name_path": "", "relative_path": "a.py"}
        assert retry_safe is False
        return "mock response"

    monkeypatch.setattr(SerenaService, "call_tool", call)
    assert main([
        "--project", str(tmp_path), "tool", "call", "jet_brains_safe_delete", "--args-json",
        '{"name_path":"","relative_path":"a.py"}',
    ]) == 0
    assert json.loads(capsys.readouterr().out) == "mock response"
