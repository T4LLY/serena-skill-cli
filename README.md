# serena-skill-cli

A thin CLI facade that keeps Serena MCP tool schemas **out of OpenCode's model context** while reusing a persistent, per-project Serena MCP/LSP backend.

## Architecture

```text
OpenCode -> shell -> serena-cli -> localhost Streamable HTTP MCP -> Serena -> LSP / JetBrains
```

OpenCode must **not** also register Serena as an MCP server, otherwise the fixed tool-schema token cost remains.

Each project gets one automatically managed Serena Tools server, and a separate REPL server only when explicitly used. The CLI stores PID/port/url plus the negotiated MCP session ID/protocol version under the user state directory; project source is never copied there. No additional bridge daemon is created.

## Requirements

- Python 3.11-3.14
- MCP Python SDK 2.3.0 (installed with this CLI). The SDK still uses the stateful `initialize` handshake; the 2026 stateless protocol is not enabled. Cached HTTP/SSE requests retain their existing transport and session semantics.
- Serena installed and initialized
- `serena` available on PATH (or set `SERENA_SKILL_SERENA_COMMAND`)
- Serena 1.x and 2.x classic Tools interface. On a cold start the CLI inspects `start-mcp-server --help` and explicitly selects `--agent-interface tools` when available. The effective interface is checked through `tools/list` at cold start. A project-level `agent_interface: REPL` can override the CLI option in Serena 2.x; in that case set it to `tools` or remove the override yourself. The CLI does not rewrite your Serena configuration.
- State files without a recorded agent interface remain readable, but the next operation replaces the old managed server once, using the existing PID-ownership checks. Warm calls add no capability probe or MCP round trip.

Current Serena installation:

```powershell
uv tool install -p 3.13 serena-agent
serena init
```


## Serena 2.x REPL

REPL is opt-in and uses a separate managed Serena process, state file and log under
`projects/<project-id>/repl`. Existing `symbol`, `edit`, `tool` and `server` commands
continue to use Tools by default. Select `--agent-interface REPL` before `symbol`
or `edit` to run the same high-level command through the REPL. No bridge daemon or MCP registration is needed.
Use the same `--project`, `--context` and `--language-backend` settings across calls.

```powershell
serena-cli repl exec --code "value = 41"
serena-cli repl exec --code "value + 1"
serena-cli repl exec --file analysis.py
serena-cli --agent-interface REPL server status --probe
serena-cli --agent-interface REPL server restart
serena-cli --agent-interface REPL server stop
```

The output is a JSON object with `session` (the Serena session, not the MCP ID) and
`result`. The last expression is returned by Serena; `print` is not a result channel.
JSON-formatted result strings are decoded, while other output is preserved as text.
Serena 2.0 uses `session_id` and 2.1 uses `session`; the CLI obtains both from
`initial_instructions`. A project-level Tools override can prevent REPL startup;
the CLI reports the mismatch and does not change the configuration.

The session is shared by REPL invocations of the same managed project, not by
individual agent conversations. A lifecycle lock serializes cells across CLI processes.
REPL state lives in Serena's memory; it survives CLI exits and MCP session refresh,
but not a Serena restart or upstream idle/LRU eviction. A private namespace marker
is checked before executing each cell. On detected namespace loss, a new namespace
is prepared and the requested cell is **not** automatically executed. Reinitialize
variables explicitly; `server restart` or `stop` deliberately discards the namespace.
The marker check adds one request to the REPL warm path, not the Tools warm path.

REPL accepts arbitrary Python executed by Serena, with possible file modifications
and other side effects. Only execute trusted code. Ambiguous failures and timeouts
are never automatically replayed. A timeout does not guarantee cancellation on the
server. Serena 2.x represents Python exceptions as ordinary textual results; callers
must inspect `result` (a zero CLI exit code only confirms a successful MCP response).
High-level `symbol`/`edit` commands use a checked result envelope internally so
REPL Python exceptions become nonzero CLI errors rather than successful output.
They return the classic tool output shape (not the raw `repl exec` session envelope)
and use the same argument mapping, backend-specific option validation and upstream
result renderers as Tools. The high-level commands are opt-in; default Tools calls
remain unchanged. No automatic fallback to Tools is attempted after an error.

```powershell
serena-cli --agent-interface REPL symbol overview src/example.py
serena-cli --agent-interface REPL symbol find Foo --path src/example.py --body
serena-cli --agent-interface REPL edit replace-body Foo --path src/example.py --content-file body.txt
serena-cli repl exec --code 's.info("lsp")'
```

LSP and JetBrains share `s.edit` for body replacement and insertion, and use
`s.lsp` or `s.jb` for backend-specific reads, rename and safe-delete. The existing
JetBrains diagnostics restriction still applies. JetBrains wildcard-only search
has a classic-tool-specific overview fallback, so the REPL wrapper rejects it;
use `symbol overview` explicitly or keep the Tools interface. Disabled upstream
facade methods remain disabled. `tool list/info/call` is Tools-only; discover REPL
capabilities through `s.info(...)`. Both server processes can access the same
project; avoid concurrent conflicting edits.

All high-level symbol edits require a nonblank symbol and file path; rename also
requires a nonblank new name. Inputs are not trimmed or rewritten. `safe-delete`
may return a normal result describing refusal because references exist; inspect
its result and verify the file before considering the edit successful. Exit code
zero is not a guarantee that a mutation occurred.

Released Serena 2.1.0 disables automatic per-edit diagnostics in classic Tools
(`EditingToolWithDiagnostics.ENABLE_DIAGNOSTICS = False`). The REPL edit facade
also does not collect them. Do not infer a clean diagnostic report from either
interface's success message. Run explicit LSP diagnostics before/after edits when
needed, or the optional JetBrains inspections via Tools if enabled. Custom builds
that enable automatic diagnostics are not equivalent to REPL in this respect;
use Tools explicitly for that behavior. No extra diagnostics requests are injected.

### Batching and measurement

A single high-level REPL command has a namespace guard request plus the actual
operation, versus the usual single warm Tools request. Select REPL primarily
for batching/filtering rather than assuming single operations are faster. For
example, count references without transferring the complete reference listing:

```powershell
serena-cli repl exec --code 'len(s.lsp.find_referencing_symbols("Foo", "src/example.py").references)'
```

The real-Serena integration test compares Tools/REPL read output, exercises a
REPL edit and reports warm CLI wall time and JSON output bytes for two separate
reads versus a batch. Run with `uv run pytest -q -s -m integration -rs` to see the
measurements; output bytes are not tokenizer measurements. No speed threshold is
imposed because language-server and host performance vary.


## Install this CLI

From this directory:

```powershell
uv tool install .
```

For development:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

Both `serena-cli` and `serena-skill` are installed as aliases.

## OpenCode skills

The OpenCode skills are maintained separately under the repository-level `skills/` directory. Install them with the npx-based skill workflow rather than through this Python CLI.

## Examples

```powershell
serena-cli --pretty symbol overview Packages/com.example/Editor/Foo.cs
serena-cli symbol find Foo/Bar --path Packages/com.example/Editor/Foo.cs
serena-cli symbol find Foo/Bar --path Packages/com.example/Editor/Foo.cs --body
serena-cli symbol refs Foo/Bar --path Packages/com.example/Editor/Foo.cs
serena-cli symbol implementations IFoo/Run --path Packages/com.example/Runtime/IFoo.cs
serena-cli symbol diagnostics Packages/com.example/Editor/Foo.cs

serena-cli edit rename Foo/Bar Baz --path Packages/com.example/Editor/Foo.cs
serena-cli edit replace-body Foo/Bar --path Packages/com.example/Editor/Foo.cs --content-file body.txt

serena-cli --pretty server status
serena-cli --pretty server status --probe
serena-cli --pretty server logs
serena-cli server stop
```

Global options must come before the command, e.g.:

```powershell
serena-cli --project C:\src\MyProject --timeout 60 --startup-timeout 180 symbol find Foo
serena-cli --project C:\src\MyProject --language-backend JetBrains symbol find Foo
```

## Output contract

Command results are emitted as JSON. Argparse-level command-line syntax or type errors are JSON on stderr with exit code 2. Runtime failures and value-level validation errors are JSON on stderr with exit code 1. `--help` and `--version` remain plain-text, human-facing output and exit successfully.

## Serena launch override

Default launch command is `serena`. To use another installation form:

```powershell
$env:SERENA_SKILL_SERENA_COMMAND = 'C:\path\to\serena.exe'
```

Windows paths containing spaces are also supported when the executable is quoted inside the command value:

```powershell
$env:SERENA_SKILL_SERENA_COMMAND = '"C:\Program Files\Serena\serena.exe"'
```

or:

```powershell
serena-cli --serena-command 'uv run serena' server start
```

The wrapper starts Serena as:

```text
serena start-mcp-server --transport streamable-http --host 127.0.0.1 --port <port> --project <root> --context ide
```

and explicitly disables dashboard/browser/gui-log startup for the background instance.

### Language backend

By default the CLI does not pass a backend override, so Serena's project/global `language_backend` configuration remains authoritative. To pass Serena a per-instance backend selection, use the same values as Serena:

```powershell
serena-cli --language-backend LSP server start
serena-cli --language-backend JetBrains server start
```

Serena's project-level `language_backend` can still take precedence over the per-instance value at startup. The CLI therefore persists the requested override separately from the effective backend advertised by the running server. Changing the requested override invalidates a server started with another override, while high-level semantic calls discover and cache the effective backend from Serena's tool set before choosing backend-specific tool names. Because Serena fixes the backend at server startup, restart the managed server after changing Serena's project/global backend configuration.

High-level symbol/edit wrappers translate Serena's backend-specific replacement tools where their contracts are equivalent. JetBrains does not expose equivalents for every LSP-only option: `--include-kind`, `--exclude-kind`, and `--substring` on `symbol find`, some `implementations`/`declaration` options, and `symbol diagnostics` fail explicitly rather than silently changing semantics. For JetBrains inspections, enable Serena's optional `jet_brains_run_inspections` tool and use the raw `tool call` escape hatch.

On Windows, the Serena process is created with `CREATE_NO_WINDOW` and a hidden `STARTUPINFO`; no helper CMD window should appear when OpenCode invokes `serena-cli`.

## Project resolution

1. explicit `--project`
2. nearest ancestor containing `.serena/project.yml` or `.git`
3. current directory

This mirrors Serena's current nearest-project behavior for normal repositories.

## Raw escape hatch

New/optional Serena tools can be used without waiting for a wrapper release:

```powershell
serena-cli --pretty tool list
serena-cli --pretty tool info get_symbols_overview
serena-cli tool call get_current_config --args-json '{}'
```

`tool list` still returns only tool names. `tool info NAME` returns the matching
advertised MCP tool object (including description, inputSchema, outputSchema and
annotations when present); an unadvertised name is an error. Inspect the contract
before a raw call; advertising does not guarantee permission to execute a tool.
Raw calls preserve upstream semantics and are not subject to the high-level symbol
edit guard (JetBrains raw safe-delete may target files/directories).

The high-level Skills intentionally do not advertise all tools, preserving progressive disclosure.

## Tests

Unit tests do not require a running Serena server:

```powershell
uv run --extra dev pytest -q -m "not integration"
```

Static checks used by CI:

```powershell
uvx ruff@0.16.7 check src tests
uvx ty@0.0.81 check src
```

CI runs the unit suite on both Windows and Linux against Python 3.11 and 3.14.

The integration test is opt-in and requires Serena:

```powershell
uv run --extra dev pytest -q -m integration
```

## Runtime behavior and performance

The first MCP connection for a project uses the official MCP Python SDK to negotiate the protocol and create a server-side session. The transport is closed **without terminating that MCP session**, and the negotiated session ID/version are persisted beside the Serena PID.

Subsequent semantic calls use the warm path:

```text
state/PID check -> one localhost HTTP POST -> tools/call -> result
```

The normal warm path does not create a new `ClientSession`, does not run `initialize`, and does not call `tools/list`. It uses an async `httpx` transport with `httpx-sse` for SSE responses, with no resident bridge process. When the effective backend has not yet been recorded for the exact running server, the first high-level wrapper call performs one `tools/list` read to identify LSP versus JetBrains; later calls return to the one-POST warm path.

If Serena returns HTTP 404 for an expired/unknown MCP session, the CLI re-initializes only the MCP session while keeping the Serena/LSP process alive, then retries once. This retry is safe for edit tools because Serena rejects an unknown session before dispatching the request. Ambiguous in-flight edit failures are still never retried automatically.

`server status` is intentionally local and fast: it checks state, PID, and listening port only. Use `server status --probe` when you explicitly want a real MCP request.

Initial Serena/backend startup has its own timeout (`--startup-timeout`, default 120 seconds), separate from normal MCP operation timeout (`--timeout`, default 30 seconds). Tool calls made while a newly started server is still inside that startup window inherit the remaining startup-timeout budget, so background language-server initialization remains covered even after MCP `initialize` has completed. This matters for large Unity/C#/Java repositories where language-server initialization can legitimately exceed 30 seconds.

Persisted server state records an OS-derived process identity for newly started Serena processes. Stop/restart only terminates a persisted PID when that identity still matches; legacy state without an identity token is removed without killing a process based on PID alone.

To measure warm-call latency on PowerShell:

```powershell
Measure-Command { serena-cli symbol find SerenaService --path src/serena_skill_cli/service.py }
```

After upgrading from 0.1.2, an existing live Serena process is reused. The first 0.1.3 call adds the cached MCP session fields to `state.json`; Serena/LSP does not need to restart.

## State and concurrency

- Windows: `%LOCALAPPDATA%\serena-skill-cli\projects\<project-id>`
- POSIX: `$XDG_STATE_HOME/serena-skill-cli/projects/<project-id>` or `~/.local/state/...`
- per-project file lock prevents duplicate Serena processes and serializes MCP-session creation/refresh for the same repository; async callers wait without blocking the event loop
- a global port-allocation lock prevents simultaneous projects from choosing the same local port until Serena owns its listening socket; MCP/LSP initialization then continues without blocking other projects
- stale PID/state is replaced automatically
- Windows PID liveness uses Win32 process handles; it does not use `os.kill(pid, 0)`
- Linux process identity uses `/proc` boot/start-time metadata; on macOS and other POSIX systems without `/proc`, identity falls back to `ps` start-time and command data, so stale-PID ownership checks are weaker and process-lifecycle protection should be treated as best-effort
- mismatched/corrupt state is removed without killing an unrelated PID

## Compatibility boundary

The wrapper depends only on:

- Serena's public CLI launch arguments
- Streamable HTTP MCP
- the named Serena LSP/JetBrains tools and their public MCP arguments

It does not import Serena's internal Python modules. Once the effective backend is cached for the running server, high-level calls go directly to the backend-specific Serena tool without an extra `list_tools` round trip. Use `serena-cli tool list` when diagnosing tools disabled by the active Serena context/modes.

## License

MIT License. Copyright (c) 2026 T4LLY. See [LICENSE](LICENSE).
