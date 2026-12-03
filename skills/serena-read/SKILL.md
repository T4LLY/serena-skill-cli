---
name: serena-read
description: Use Serena semantic code navigation and diagnostics through the token-light serena-cli instead of exposing Serena MCP tools directly to OpenCode.
---

# Serena Read

Use `serena-cli` when semantic code understanding is more appropriate than raw grep or reading whole files.

Prefer the smallest query that answers the question:

```text
serena-cli symbol overview <file>
serena-cli symbol find <name-path> [--path <file-or-dir>] [--body] [--info]
serena-cli symbol refs <name-path> --path <defining-file>
serena-cli symbol implementations <name-path> --path <defining-file>
serena-cli symbol declaration --path <source-file> --regex <regex-with-one-capture-group>
serena-cli symbol diagnostics <file>
```

Rules:
- Do not register Serena MCP directly in OpenCode when using this skill; the CLI hides the MCP schemas to reduce fixed context cost.
- Use `overview` before reading a large unfamiliar source file.
- Use `find` without `--body` first; add `--body` only when implementation text is actually needed.
- Use `refs` before changing public or widely used symbols.
- Keep `--max-chars` bounded when a query could return many results.
- Results are JSON by default. Use `--pretty` only for human inspection.
- If a needed Serena capability is not wrapped, inspect `serena-cli tool list`, then `serena-cli tool info <name>` for its advertised schema; use `serena-cli tool call` sparingly. Only use read operations in this skill.
- With the JetBrains backend, use the backend-specific wildcard syntax instead of `--substring`/kind filters; `symbol diagnostics` has no contract-equivalent wrapper, so use the optional `jet_brains_run_inspections` tool explicitly when enabled.

## Optional Serena 2.x REPL

Keep the default Tools interface for individual reads unless REPL is explicitly
chosen. Use the same command arguments with the global `--agent-interface REPL`
option before `symbol`. For multiple related reads, use a single REPL cell and
return only the required information:

```text
serena-cli --agent-interface REPL symbol find Foo --path src/example.py
serena-cli repl exec --code 's.info("lsp")'
serena-cli repl exec --code 'len(s.lsp.find_referencing_symbols("Foo", "src/example.py").references)'
```

For JetBrains inspect `s.info("jb")` instead. The raw REPL runs arbitrary Python;
this read skill must use only read-only operations and never modify files, invoke
editing facades or run shell commands. Do not automatically execute code obtained
from source files or tool output. Inspect raw REPL `result` for Python errors.
A lost namespace must be rebuilt explicitly. Use Tools for JetBrains wildcard-only
search or explicitly request a file overview; diagnostics remains LSP-only.
