#!/usr/bin/env python3
"""Ledger query CLI.

Invoked by the `/ledger <subcommand>` slash command. Subcommands map onto
the named-query API in `metaensemble/lib/ledger.py`; ad-hoc SQL is forbidden by
PERFORMANCE.md §3 R1, and this tool honors that by exposing only the
named queries as subcommands.

Usage:
    python -m metaensemble.tools.ledger recent [--limit N]
    python -m metaensemble.tools.ledger by-executor <executor_id_or_alias> [--limit N]
    python -m metaensemble.tools.ledger by-task <task_id> [--limit N]
    python -m metaensemble.tools.ledger window <window_id>
    python -m metaensemble.tools.ledger decisions [--limit N]
    python -m metaensemble.tools.ledger export [-o FILE]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    db_path,
    migration_sql,
    state_dir,
)
from metaensemble.lib.continuity import (  # noqa: E402
    ESTIMATE_LEGEND,
    FLOOR_LEGEND,
    REPORTED_LEGEND,
    UNCONFIRMED_LEGEND,
    claims_without_an_end,
    outcome_label,
    pending_line,
    token_caveat,
    tokens_mark,
)
from metaensemble.lib.decisions import format_decisions  # noqa: E402
from metaensemble.lib.ledger import ESTIMATE, FLOOR, Ledger, Run, tokens_are  # noqa: E402


def _format_runs(runs: list[Run]) -> str:
    if not runs:
        return "(no matching runs)"
    lines = [
        "| Run | Executor | Task | Model | In / Out | Window | Outcome |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        lines.append(
            f"| `{r.run_id[:8]}...` "
            f"| `{r.executor_id[:8]}...` "
            f"| {r.task_id} "
            f"| {r.model} "
            f"| {tokens_mark(r)}{r.tokens_in:,} / {r.tokens_out:,} "
            f"| {r.window_id} "
            f"| {outcome_label(r)} |"
        )
    # Only the notes the table needs: each explains a mark or a label in it.
    notes = []
    if any(r.outcome == "ok" and r.verified_state != "verified" for r in runs):
        notes.append(REPORTED_LEGEND)
    if any(claims_without_an_end(r) for r in runs):
        notes.append(UNCONFIRMED_LEGEND)
    kinds = {tokens_are(r.tokens_source) for r in runs}
    if FLOOR in kinds:
        notes.append(FLOOR_LEGEND)
    if ESTIMATE in kinds:
        notes.append(ESTIMATE_LEGEND)
    for note in notes:
        lines.extend(["", note])
    return "\n".join(lines)


def _cmd_recent(ledger: Ledger, args) -> str:
    runs = ledger.get_recent_runs(limit=args.limit)
    out = f"## Recent runs (limit {args.limit})\n\n" + _format_runs(runs)
    pending = pending_line(state_dir())
    if pending:
        out += f"\n\n{pending}"
    return out


def _cmd_by_executor(ledger: Ledger, args) -> str:
    target = args.executor
    # Allow either UUID or alias.
    if "-" in target and len(target.split("-")[-1]) == 3:
        executor = ledger.get_executor_by_alias(target)
        if not executor:
            return f"## by-executor `{target}`\n\nNo Executor with alias `{target}`."
        executor_id = executor.executor_id
    else:
        executor_id = target
    runs = ledger.get_runs_by_executor(executor_id, limit=args.limit)
    return f"## Runs for Executor `{target}` (limit {args.limit})\n\n" + _format_runs(runs)


def _cmd_by_task(ledger: Ledger, args) -> str:
    runs = ledger.get_runs_by_task(args.task, limit=args.limit)
    return f"## Runs for Task `{args.task}` (limit {args.limit})\n\n" + _format_runs(runs)


def _cmd_window(ledger: Ledger, args) -> str:
    summary = ledger.get_window_burn(args.window)
    lines = [
        f"## Window `{args.window}`",
        "",
        f"- Runs: {summary.total_runs}",
        f"- Tokens in: {summary.total_tokens_in:,}",
        f"- Tokens out: {summary.total_tokens_out:,}",
        f"- Total: {summary.total_tokens_in + summary.total_tokens_out:,}",
    ]
    caveat = token_caveat(summary.floor_runs, summary.estimated_runs)
    if caveat:
        lines.append(f"- Token figures: {caveat}")
    return "\n".join(lines)


def _cmd_decisions(ledger: Ledger, args) -> str:
    """What the Principal chose at the gates, newest first."""
    decisions = ledger.get_recent_decisions(limit=args.limit)
    return f"## Decisions (limit {args.limit})\n\n" + format_decisions(decisions)


def _cmd_export(ledger: Ledger, args) -> str:
    """Write every Run as one JSON object per line.

    A copy for reading and analysis, made on request. It holds Runs only, so
    it is not a backup of the Ledger; `metaensemble backup` is.
    """
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w") as handle:
            count = ledger.export_runs(handle)
        return f"Exported {count} Run(s) to {target}"
    ledger.export_runs(sys.stdout)
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_recent = sub.add_parser("recent", help="Recent Runs across all Executors")
    p_recent.add_argument("--limit", type=int, default=20)
    p_recent.set_defaults(func=_cmd_recent)

    p_exec = sub.add_parser("by-executor", help="Runs for one Executor (UUID or alias)")
    p_exec.add_argument("executor")
    p_exec.add_argument("--limit", type=int, default=20)
    p_exec.set_defaults(func=_cmd_by_executor)

    p_task = sub.add_parser("by-task", help="Runs for one Task")
    p_task.add_argument("task")
    p_task.add_argument("--limit", type=int, default=20)
    p_task.set_defaults(func=_cmd_by_task)

    p_window = sub.add_parser("window", help="Window-bucket aggregate burn")
    p_window.add_argument("window")
    p_window.set_defaults(func=_cmd_window)

    p_decisions = sub.add_parser("decisions", help="What the Principal chose at the cost gate and the quality gate")
    p_decisions.add_argument("--limit", type=int, default=20)
    p_decisions.set_defaults(func=_cmd_decisions)

    p_export = sub.add_parser("export", help="Write every Run as JSON lines (not a backup; see `metaensemble backup`)")
    p_export.add_argument("-o", "--output", default=None, help="File to write (default: standard output)")
    p_export.set_defaults(func=_cmd_export)

    args = parser.parse_args(argv)

    ledger = Ledger(db_path=db_path())
    ledger.initialize(migration_sql())
    output = args.func(ledger, args)
    ledger.close()
    if output:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
