#!/usr/bin/env python3
"""Print a one-screen Ledger growth and run-mix digest.

Invoked by `metaensemble stats`. Emits Markdown for direct relay.

PERFORMANCE.md §5.1 documents measured Ledger growth (~1.6 KiB/Run);
this tool shows a live project its own numbers next to that expectation
so drift in the storage constant is visible without lab measurement.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    current_window_id,
    db_path,
    migration_sql,
)
from metaensemble.lib.continuity import token_caveat  # noqa: E402
from metaensemble.lib.ledger import Ledger  # noqa: E402


# PERFORMANCE.md §5.1: measured on the current schema with every column
# populated, from a Run with no check findings to one with findings on all
# five axes. Shown for comparison, not enforced.
EXPECTED_KIB_PER_RUN = "1.3 to 4.3"
TOP_EXECUTOR_LIMIT = 5


def _file_size(path: Path) -> int:
    """Size in bytes; 0 when the file does not exist yet."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _kib(size_bytes: int) -> str:
    return f"{size_bytes / 1024:,.1f} KiB"


def _verification_lines(counts: dict[str, int]) -> list[str]:
    """How far the `ok` Runs were verified. Empty when there are none."""
    total = sum(counts.values())
    if not total:
        return []
    verified = counts.get("verified", 0)
    return [
        f"- Of the {total} `ok` Run(s): {verified} verified by the quality gate, "
        f"{total - verified} as reported (no check ran, or it did not pass)"
    ]


def render() -> str:
    ledger = Ledger(db_path=db_path())
    ledger.initialize(migration_sql())

    outcome_counts = ledger.get_outcome_counts()
    total_runs = sum(outcome_counts.values())
    if total_runs == 0:
        ledger.close()
        return (
            "## Ledger stats\n\n"
            "(no Runs recorded yet — dispatch a Task and check back)"
        )

    ok_verification = ledger.get_ok_verification_counts()
    top_executors = ledger.get_executor_run_counts(limit=TOP_EXECUTOR_LIMIT)
    window_id = current_window_id()
    window_burn = ledger.get_window_burn(window_id)
    ledger.close()

    # The write-ahead log holds rows not yet folded into the main file.
    db_size = _file_size(db_path())
    wal_size = _file_size(Path(str(db_path()) + "-wal"))
    total_size = db_size + wal_size
    # total_runs > 0 here — the empty Ledger returned above.
    kib_per_run = total_size / 1024 / total_runs

    mix = ", ".join(
        f"{outcome} {count} ({count / total_runs * 100:.1f}%)"
        for outcome, count in sorted(
            outcome_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    )

    lines = [
        "## Ledger stats",
        "",
        f"- Runs recorded: {total_runs}",
        f"- Outcome mix: {mix}",
        *_verification_lines(ok_verification),
        "",
        "### Footprint",
        "",
        "| Store | Size |",
        "|---|---|",
        f"| SQLite (`department.db`) | {_kib(db_size)} |",
        f"| Write-ahead log (`department.db-wal`) | {_kib(wal_size)} |",
        f"| Total | {_kib(total_size)} |",
        "",
        f"- Growth: {kib_per_run:.1f} KiB/Run "
        f"(PERFORMANCE.md §5.1 measured {EXPECTED_KIB_PER_RUN} KiB/Run, by how much the check stored)",
        "",
        f"### Top Executors by Run count (max {TOP_EXECUTOR_LIMIT})",
        "",
        "| Alias | Role | Runs |",
        "|---|---|---|",
    ]
    for entry in top_executors:
        lines.append(f"| `{entry.alias}` | {entry.role_id} | {entry.run_count} |")

    window_tokens = window_burn.total_tokens_in + window_burn.total_tokens_out
    caveat = token_caveat(window_burn.floor_runs, window_burn.estimated_runs)
    lines.extend([
        "",
        f"- Current window `{window_id}`: {window_burn.total_runs} Run(s), "
        f"{window_tokens:,} tokens (dispatched Runs only{'; ' + caveat if caveat else ''})",
    ])
    return "\n".join(lines)


def main() -> int:
    print(render())
    return 0


if __name__ == "__main__":
    sys.exit(main())
