import importlib.util
import shutil
from pathlib import Path

import pytest

from serena_skill_cli.mcp_client import MCPClient
from serena_skill_cli.service import SerenaService
from serena_skill_cli.state import ServerState

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_real_serena_cached_session_survives_across_cli_style_calls(tmp_path: Path, monkeypatch):
    if shutil.which("serena") is None or importlib.util.find_spec("mcp") is None:
        pytest.skip("requires installed Serena and MCP SDK")
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "fixture"
    project.mkdir()
    (project / ".git").mkdir()
    (project / "sample.py").write_text("class Foo:\n    def hello(self):\n        return 1\n")
    service = SerenaService(project, timeout=60)
    try:
        state = await service.ensure_server()
        assert state.has_cached_session
        assert state.agent_interface == "tools"
        first_session = state.mcp_session_id

        # Force the SDK path (no cached ID) as well as the normal warm transport.
        sdk_client = MCPClient(timeout=60)
        assert "find_symbol" in await sdk_client.list_tools(state.url)
        sdk_contract = await sdk_client.tool_info(state.url, "find_symbol")
        cached_contract = await service.tool_info("find_symbol")
        assert sdk_contract["name"] == cached_contract["name"] == "find_symbol"
        assert sdk_contract["inputSchema"] == cached_contract["inputSchema"]
        assert "name_path_pattern" in cached_contract["inputSchema"]["properties"]
        sdk_overview = await sdk_client.call_tool(
            state.url, "get_symbols_overview", {"relative_path": "sample.py", "depth": -1, "max_answer_chars": -1}
        )
        assert "Foo" in str(sdk_overview)

        tools = await service.list_tools()
        assert "serena_repl" not in tools
        assert "find_symbol" in tools
        assert "get_symbols_overview" in tools

        overview = await service.call_tool(
            "get_symbols_overview",
            {"relative_path": "sample.py", "depth": -1, "max_answer_chars": -1},
            retry_safe=True,
        )
        assert "Foo" in str(overview)

        persisted = ServerState.load(service.paths.state_file)
        assert persisted is not None
        assert persisted.mcp_session_id == first_session

        # A second service object models another short-lived serena-cli process.
        second = SerenaService(project, timeout=60)
        result = await second.call_tool(
            "find_symbol",
            {
                "name_path_pattern": "Foo",
                "relative_path": "sample.py",
                "include_body": False,
                "depth": 0,
                "include_info": False,
                "substring_matching": False,
                "max_answer_chars": -1,
                "max_matches": -1,
            },
            retry_safe=True,
        )
        assert "Foo" in str(result)
        persisted_after = ServerState.load(service.paths.state_file)
        assert persisted_after is not None
        assert persisted_after.mcp_session_id == first_session
        assert persisted_after.agent_interface == "tools"
    finally:
        service.stop()


def test_real_serena_repl_across_cli_processes(tmp_path, monkeypatch):
    import ast
    import json
    import subprocess
    import sys
    import time

    from serena_skill_cli.process import supports_agent_interface
    from serena_skill_cli.repl_adapter import ReplService

    if shutil.which("serena") is None or importlib.util.find_spec("mcp") is None:
        pytest.skip("requires installed Serena and MCP SDK")
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "fixture-repl"
    project.mkdir()
    (project / ".git").mkdir()
    (project / "sample.py").write_text("class Foo:\n    def hello(self):\n        return 1\n", encoding="utf-8")
    if not supports_agent_interface(project):
        pytest.skip("requires Serena 2.x REPL")
    service = ReplService(project, timeout=60, language_backend="LSP")

    def invoke(*args, interface="REPL"):
        return subprocess.run(
            [sys.executable, "-m", "serena_skill_cli", "--project", str(project), "--language-backend", "LSP",
             "--timeout", "60", "--agent-interface", interface, *args],
            capture_output=True, text=True, encoding="utf-8", timeout=240, check=False,
        )

    def execute(*args):
        proc = invoke("repl", "exec", *args)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    tools_service = SerenaService(project, timeout=60, language_backend="LSP")
    try:
        first = execute("--code", "value = 41\nvalue")
        cell = tmp_path / "cell.py"
        cell.write_text("value + 1", encoding="utf-8")
        second = execute("--file", str(cell))
        assert first["result"] == 41
        assert second == {"session": first["session"], "result": 42}
        symbols = execute("--code", 's.lsp.find_symbol("Foo", depth=1)')
        assert "Foo" in str(symbols["result"])
        state = ServerState.load(service.paths.state_file)
        assert state is not None
        assert state.agent_interface == "REPL"
        assert state.serena_session_id == first["session"]
        assert state.language_backend == "LSP"

        # Compare identical operations on the two interfaces, after warming both.
        queries = [("symbol", "overview", "sample.py"), ("symbol", "find", "Foo", "--path", "sample.py")]

        def reads(interface):
            started = time.perf_counter()
            responses = [invoke(*query, interface=interface) for query in queries]
            for response in responses:
                assert response.returncode == 0, response.stderr
            elapsed = time.perf_counter() - started
            return [json.loads(response.stdout) for response in responses], elapsed, sum(
                len(response.stdout.encode("utf-8")) for response in responses
            )

        reads("tools")
        reads("REPL")
        classic, tools_time, tools_bytes = reads("tools")
        wrapped, repl_time, repl_bytes = reads("REPL")
        assert classic == wrapped
        started = time.perf_counter()
        batch = invoke(
            "repl", "exec", "--code",
            'import json\njson.dumps([s.lsp.get_symbols_overview("sample.py").represent(), '
            's.lsp.find_symbol("Foo", relative_path="sample.py").represent()])',
        )
        batch_time = time.perf_counter() - started
        assert batch.returncode == 0, batch.stderr
        batch_values = json.loads(batch.stdout)["result"]
        for original, raw in zip(classic, batch_values, strict=True):
            if isinstance(original, dict) and set(original) == {"result"}:
                assert original["result"] == raw
            else:
                assert original == json.loads(raw)
        print(
            f"Warm CLI: Tools {tools_time:.3f}s/{tools_bytes} bytes; "
            f"REPL wrappers {repl_time:.3f}s/{repl_bytes} bytes; "
            f"REPL batch {batch_time:.3f}s/{len(batch.stdout.encode('utf-8'))} bytes"
        )
        tools_service.stop()
        invalid = invoke("symbol", "overview", "missing.py")
        assert invalid.returncode == 1
        assert json.loads(invalid.stderr)["error_type"] == "SerenaToolError"
        before = invoke("symbol", "find", "Foo/hello", "--path", "sample.py", "--body")
        assert before.returncode == 0, before.stderr
        assert "return 1" in before.stdout
        # Serena replaces from the symbol's start column, not the beginning of
        # the line. Subsequent lines must retain their absolute indentation.
        edited = invoke(
            "edit", "replace-body", "Foo/hello", "--path", "sample.py",
            "--content", "def hello(self):\n        return 2",
        )
        assert edited.returncode == 0, edited.stderr
        source = (project / "sample.py").read_text(encoding="utf-8")
        assert source == "class Foo:\n    def hello(self):\n        return 2\n"
        module = ast.parse(source)
        cls = module.body[0]
        assert isinstance(cls, ast.ClassDef) and cls.name == "Foo"
        method = cls.body[0]
        assert isinstance(method, ast.FunctionDef) and method.name == "hello"
        statement = method.body[0]
        assert isinstance(statement, ast.Return)
        assert isinstance(statement.value, ast.Constant) and statement.value.value == 2
        after = invoke("symbol", "find", "Foo/hello", "--path", "sample.py", "--body")
        assert after.returncode == 0, after.stderr
        assert "return 2" in after.stdout
    finally:
        try:
            tools_service.stop()
        finally:
            service.stop()
