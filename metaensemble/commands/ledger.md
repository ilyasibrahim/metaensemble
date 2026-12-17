---
name: ledger
description: Query the Ledger via named subcommands. Subcommands — recent, by-executor, by-task, window, decisions, export. Forbidden — ad-hoc SQL.
---

When the Principal invokes `/ledger <subcommand> [args]`, run the runner and relay its output unchanged:

```bash
"$HOME/.metaensemble/runtime/bin/me-run" ledger <subcommand> [args]
```

Subcommands:

- `recent [--limit N]` — most recent Runs across all Executors (default 20)
- `by-executor <executor_id_or_alias> [--limit N]` — Runs for one Executor; accepts UUID or alias
- `by-task <task_id> [--limit N]` — Runs for one Task
- `window <window_id>` — aggregate burn for one 5-hour window bucket
- `decisions [--limit N]` — what the Principal chose at the cost gate and the quality gate, newest first: what the gate said, the option chosen, and whether it let through something the gate had held or flagged
- `export [-o FILE]` — every Run as JSON lines, for reading elsewhere. Not a backup; `metaensemble backup` is.

An outcome shown as `ok (reported)` is what the Executor said. `ok (verified)` passed every enabled check. `unknown (reported ok)` is a claim that nothing confirmed. A token figure marked `≥` is a floor, and one marked `~` is an estimate. Relay the labels, the marks and the notes under the table as printed.

Per `PERFORMANCE.md` §3 R1, every subcommand maps to a named query in `metaensemble/lib/ledger.py`. Ad-hoc SQL is forbidden; if the Principal asks a question that no subcommand answers, propose a new named query in `lib/ledger.py` rather than reaching for raw SQL.
