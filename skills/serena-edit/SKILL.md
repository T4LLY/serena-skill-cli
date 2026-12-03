---
name: serena-edit
description: Perform symbol-aware refactors and structural edits through the token-light serena-cli Serena frontend.
---

# Serena Edit

Use semantic edits when they are safer than textual replacement.

```text
serena-cli edit rename <name-path> <new-name> --path <defining-file>
serena-cli edit replace-body <name-path> --path <file> --content-file <file>
serena-cli edit insert-before <name-path> --path <file> --content-file <file>
serena-cli edit insert-after <name-path> --path <file> --content-file <file>
serena-cli edit safe-delete <name-path> --path <defining-file>
```

Rules:
- Before `replace-body`, retrieve the exact symbol with `serena-cli symbol find ... --body`.
- For `replace-body`, preserve the original symbol indentation on subsequent lines (including nested Python methods).
  Serena inserts at the symbol start column and does not automatically reindent the replacement.
  For insert-before/after, supply the full indentation of the inserted lines.
- Before rename or safe delete, inspect references when the impact is not already obvious.
- Prefer `--content-file` for multiline code to avoid shell quoting errors.
- After edits, run the project tests/build and diagnostics when useful. Use `serena-cli symbol diagnostics` with LSP; with JetBrains use the optional `jet_brains_run_inspections` tool explicitly when enabled.
- Never broaden the requested change merely because a semantic edit makes it easy.

## Optional Serena 2.x REPL

The existing commands also accept the global `--agent-interface REPL` option
before `edit` (and before `symbol` for preparatory reads). Tools remains the default.
For example:

```text
serena-cli --agent-interface REPL symbol find Foo --path src/example.py --body
serena-cli --agent-interface REPL edit replace-body Foo --path src/example.py --content-file body.txt
```

Prefer these checked wrappers for individual edits. Use `repl exec --file` only
when a batch of requested edits genuinely needs Python control flow; read-only
inspection must precede such a batch. Raw REPL execution is not transactional
and Python errors may be textual results. Never automatically replay an edit
or batch after a timeout, lost session or uncertain result; inspect actual files
first. Never switch to Tools to retry an uncertain REPL edit. Do not run conflicting
edits through the two server interfaces concurrently. Respect upstream facade
availability and project restrictions; do not bypass a disabled editing method.
