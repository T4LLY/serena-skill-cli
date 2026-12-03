from dataclasses import replace
from pathlib import Path

import pytest
from service_test_support import FakeClient, cached_state

from serena_skill_cli.cli import build_parser
from serena_skill_cli.errors import MCPCallError, MCPSessionExpiredError, ReplSessionLostError, ServerStartError
from serena_skill_cli.mcp_client import _normalize_result
from serena_skill_cli.process import build_server_command
from serena_skill_cli.repl_adapter import ReplService, parse_session
from serena_skill_cli.service import SerenaService
from serena_skill_cli.state import ServerState


def instructions(session="abcdef12", parameter="session"):
    return (
        "<serena>\n<active-project>example</active-project>\n<session>\n"
        f"Your Serena session id is `{session}`. Pass it as the `{parameter}` parameter to tools which require it.\n"
        "</session>\n</serena>"
    )


@pytest.mark.parametrize("parameter", ["session", "session_id"])
def test_parse_session(parameter):
    assert parse_session(instructions(parameter=parameter)) == ("abcdef12", parameter)


def test_parse_session_rejects_unrecognized_instructions():
    with pytest.raises(ServerStartError):
        parse_session("Your Serena session id is `abcdef12`.")


def test_structured_string_result_is_normalized_only_when_requested():
    raw = {"structuredContent": {"result": '{"count": 2}'}}
    assert _normalize_result(raw, unwrap_string_result=True) == {"count": 2}
    assert _normalize_result(raw) == {"result": '{"count": 2}'}


def test_repl_command_requires_modern_serena(tmp_path):
    with pytest.raises(ServerStartError, match="requires Serena 2.x"):
        build_server_command(tmp_path, 19400, "ide", agent_interface="REPL")
    cmd = build_server_command(tmp_path, 19400, "ide", supports_agent_interface=True, agent_interface="REPL")
    assert cmd[cmd.index("--agent-interface") + 1] == "REPL"


def test_cli_parser_repl_code_and_file():
    parser = build_parser()
    assert parser.parse_args(["repl", "exec", "--code", "1+1"]).code == "1+1"
    assert parser.parse_args(["repl", "exec", "--file", "cell.py"]).file == Path("cell.py")
    assert parser.parse_args(["--agent-interface", "REPL", "server", "stop"]).agent_interface == "REPL"


class FakeReplClient(FakeClient):
    def __init__(self, parameter="session", backend="lsp"):
        super().__init__(["serena_repl", "initial_instructions"])
        self.parameter = parameter
        self.backend = backend
        self.namespaces = {}
        self.calls = []
        self.expire_once = False
        self.fail_cell = False
        self.session_number = 0

    async def call_tool(self, url, tool, arguments, **kwargs):
        self.calls.append((tool, arguments.copy()))
        if tool == "initial_instructions":
            self.session_number += 1
            return instructions(f"{self.session_number:08x}", self.parameter)
        assert tool == "serena_repl"
        assert set(arguments) == {self.parameter, "code"}
        code = arguments["code"]
        if self.expire_once and code == "value + 1":
            self.expire_once = False
            raise MCPSessionExpiredError("expired")
        if self.fail_cell and code == "value + 1":
            raise MCPCallError("unknown result")
        session = arguments[self.parameter]
        namespace = self.namespaces.setdefault(session, {})
        # Model only the notebook cells used by these tests; never execute arbitrary Python.
        guard = "__serena_skill_cli_session"
        token = f"serena-skill-cli:{session}"
        initialization = (
            f"{guard} = {token!r}\n"
            f"{guard} + (':LSP' if hasattr(s, 'lsp') else ':JetBrains' if hasattr(s, 'jb') else ':unknown')"
        )
        if code == initialization:
            namespace[guard] = token
            backend = {"lsp": "LSP", "jb": "JetBrains"}.get(self.backend, "unknown")
            return f"{token}:{backend}"
        if code == f"globals().get({guard!r}, 'missing')":
            return namespace.get(guard, "missing")
        if code == "value = 41\nvalue":
            namespace["value"] = 41
            return 41
        if code == "value = 0\nvalue":
            namespace["value"] = 0
            return 0
        if code == "value + 1":
            return namespace["value"] + 1
        if code == "value += 1\nvalue":
            namespace["value"] += 1
            return namespace["value"]
        if code == "1 + 1":
            return 2
        raise AssertionError(f"Unexpected fake REPL cell: {code!r}")


async def setup_repl(tmp_path, monkeypatch, parameter="session", backend="lsp"):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    service = ReplService(tmp_path)
    service.client = FakeReplClient(parameter, backend)
    state = await service._confirm_started_interface(cached_state(tmp_path))
    monkeypatch.setattr(service.server_manager, "process_matches_state", lambda _state: True)
    return service, state


@pytest.mark.asyncio
@pytest.mark.parametrize(("parameter", "backend", "expected"), [("session", "lsp", "LSP"),
                                                                ("session_id", "jb", "JetBrains")])
async def test_repl_persists_namespace_across_services(tmp_path, monkeypatch, parameter, backend, expected):
    first, state = await setup_repl(tmp_path, monkeypatch, parameter, backend)
    assert state.language_backend == expected
    assert first.paths.state_file != SerenaService(tmp_path).paths.state_file
    assert await first.execute("value = 41\nvalue") == {"session": state.serena_session_id, "result": 41}
    second = ReplService(tmp_path)
    second.client = first.client
    monkeypatch.setattr(second.server_manager, "process_matches_state", lambda _state: True)
    assert await second.execute("value + 1") == {"session": state.serena_session_id, "result": 42}
    assert first.client.list_calls == 1
    assert first.client.initialize_calls == 0
    assert ServerState.load(second.paths.state_file) == state


@pytest.mark.asyncio
async def test_repl_refreshes_only_mcp_session(tmp_path, monkeypatch):
    service, state = await setup_repl(tmp_path, monkeypatch)
    await service.execute("value = 41\nvalue")
    service.client.expire_once = True
    assert (await service.execute("value + 1"))["result"] == 42
    updated = ServerState.load(service.paths.state_file)
    assert updated is not None
    assert updated.serena_session_id == state.serena_session_id
    assert updated.mcp_session_id != state.mcp_session_id
    assert service.client.initialize_calls == 1


@pytest.mark.asyncio
async def test_lost_namespace_never_runs_user_cell(tmp_path, monkeypatch):
    service, state = await setup_repl(tmp_path, monkeypatch)
    service.client.namespaces.clear()
    with pytest.raises(ReplSessionLostError, match="cell not executed"):
        await service.execute("value + 1")
    assert not any(args.get("code") == "value + 1" for _, args in service.client.calls)
    updated = ServerState.load(service.paths.state_file)
    assert updated is not None
    assert updated.serena_session_id != state.serena_session_id
    assert (await service.execute("1 + 1"))["result"] == 2


@pytest.mark.asyncio
async def test_ambiguous_cell_is_not_replayed(tmp_path, monkeypatch):
    service, _ = await setup_repl(tmp_path, monkeypatch)
    service.client.fail_cell = True
    with pytest.raises(MCPCallError):
        await service.execute("value + 1")
    assert sum(args.get("code") == "value + 1" for _, args in service.client.calls) == 1
    assert service.client.initialize_calls == 0


@pytest.mark.asyncio
async def test_wrong_interface_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("SERENA_SKILL_STATE_DIR", str(tmp_path / "state"))
    service = ReplService(tmp_path)
    service.client = FakeClient(["find_symbol"])
    with pytest.raises(ServerStartError, match="did not expose"):
        await service._confirm_started_interface(cached_state(tmp_path))


def test_state_rejects_partial_repl_session(tmp_path):
    state = replace(cached_state(tmp_path), agent_interface="REPL", serena_session_id="abcdef12")
    file = tmp_path / "state.json"
    state.save(file)
    assert ServerState.load(file) is None


@pytest.mark.asyncio
async def test_concurrent_services_serialize_cells(tmp_path, monkeypatch):
    import asyncio

    first, _ = await setup_repl(tmp_path, monkeypatch)
    second = ReplService(tmp_path)
    second.client = first.client
    monkeypatch.setattr(second.server_manager, "process_matches_state", lambda _state: True)
    original_call = first.client.call_tool
    active = 0
    peak = 0

    async def slow_call(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return await original_call(*args, **kwargs)
        finally:
            active -= 1

    first.client.call_tool = slow_call
    await first.execute("value = 0\nvalue")
    results = await asyncio.gather(first.execute("value += 1\nvalue"), second.execute("value += 1\nvalue"))
    assert sorted(result["result"] for result in results) == [1, 2]
    assert peak == 1


@pytest.mark.asyncio
async def test_repl_total_timeout_does_not_retry(tmp_path, monkeypatch):
    import asyncio

    service, _ = await setup_repl(tmp_path, monkeypatch)
    original_call = service.client.call_tool
    attempted = []

    async def slow_call(url, tool, arguments, **kwargs):
        if arguments.get("code") == "value + 1":
            attempted.append(True)
            await asyncio.sleep(1)
        return await original_call(url, tool, arguments, **kwargs)

    service.client.call_tool = slow_call
    monkeypatch.setattr(service, "_tool_timeout", lambda _state: 0.02)
    with pytest.raises(MCPCallError, match="not retried"):
        await service.execute("value + 1")
    assert len(attempted) == 1
