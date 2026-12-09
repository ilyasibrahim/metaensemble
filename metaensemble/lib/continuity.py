"""What an Executor carries from one dispatch to the next.

An Executor keeps its identity across sessions, and the Ledger keeps what it
did: every Run's outcome, how far it was verified, the files it touched, and
its delivered report, saved in the project. This module turns that record
into the short history a standing Executor is handed when it is dispatched
again, and into the longer one `/relaunch` shows.

The history carries pointers, not contents. It names each report by path and
leaves the reading to the Executor, so continuity costs a few hundred tokens
however long the history grows.
"""
from __future__ import annotations

import json
from pathlib import Path

from metaensemble.lib.ledger import ESTIMATE, FLOOR, Executor, Ledger, Run, tokens_are

DISPATCH_HISTORY_RUNS = 5
DISPATCH_HISTORY_CHARS = 1800
_FILES_SHOWN = 4


_REPORTED = ("ok", "partial", "failed")


def outcome_label(run: Run) -> str:
    """The Run's outcome, with how far it was verified.

    A reported success that no check backed is labelled as reported. A Run
    that was not seen to end is shown with what the agent last reported, when
    it reported anything. That is a claim, and the label keeps it apart from
    the outcome: `unknown (reported ok)` is not an `ok`.
    """
    if run.outcome == "ok":
        if run.verified_state == "verified":
            return "ok (verified)"
        if run.verified_state == "failed":
            return "ok (reported; checks found problems)"
        if run.verified_state == "partial":
            return "ok (reported; partly verified)"
        return "ok (reported)"
    if run.outcome not in _REPORTED and run.reported_outcome in _REPORTED:
        return f"{run.outcome} (reported {run.reported_outcome})"
    return run.outcome


def claims_without_an_end(run: Run) -> bool:
    """True when the Run's label carries a report that nothing confirmed."""
    return run.outcome not in _REPORTED and run.reported_outcome in _REPORTED


REPORTED_LEGEND = "`ok (reported)`: the agent reported success and no check verified it."
UNCONFIRMED_LEGEND = (
    "`unknown (reported ...)`: the agent's last report; nothing confirmed that its work ended there."
)
FLOOR_MARK = "≥"
ESTIMATE_MARK = "~"
FLOOR_LEGEND = (
    f"`{FLOOR_MARK}`: at least this much. The agent's own record did not show its last message, "
    "the Run's end was not seen, or only its final request was reported."
)
ESTIMATE_LEGEND = f"`{ESTIMATE_MARK}`: estimated from the length of the text. No usage was reported."


def tokens_mark(run: Run) -> str:
    """The mark to put before a Run's token figure, empty when it is the whole Run."""
    kind = tokens_are(run.tokens_source)
    if kind == FLOOR:
        return f"{FLOOR_MARK} "
    if kind == ESTIMATE:
        return f"{ESTIMATE_MARK} "
    return ""


def token_caveat(floor_runs: int, estimated_runs: int) -> str | None:
    """What to say beside a token total that holds figures short of the whole Run, or None."""
    parts = []
    if floor_runs:
        parts.append(f"at least: {floor_runs} Run(s) counted at a floor")
    if estimated_runs:
        parts.append(f"{estimated_runs} Run(s) estimated")
    return "; ".join(parts) if parts else None


def token_caveat_line(floor_runs: int, estimated_runs: int) -> str | None:
    """The same as a line of its own, for a summary that shows the window's dispatched-Run tokens."""
    caveat = token_caveat(floor_runs, estimated_runs)
    return f"Tokens of dispatched Runs, this window: {caveat}" if caveat else None


def token_caveat_for(runs: list[Run]) -> str | None:
    """The same, for a list of Runs."""
    kinds = [tokens_are(run.tokens_source) for run in runs]
    return token_caveat(kinds.count(FLOOR), kinds.count(ESTIMATE))


def outcome_mix(runs: list[Run]) -> str:
    """Runs counted by outcome label, most frequent first."""
    counts: dict[str, int] = {}
    for run in runs:
        label = outcome_label(run)
        counts[label] = counts.get(label, 0) + 1
    return ", ".join(f"{label} {count}" for label, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def pending_line(state_dir: Path) -> str | None:
    """One line about dispatches that are not in the Ledger yet, or None.

    A Run is written once there is evidence of how it ended. Until then it is
    pending, and no list of recorded Runs shows it.
    """
    from metaensemble.lib.sidecar import iter_pending

    try:
        pending = iter_pending(Path(state_dir))
    except OSError:
        return None
    if not pending:
        return None
    stopped = sum(1 for p in pending if isinstance((p.extra or {}).get("stop"), dict))
    line = f"{len(pending)} Run(s) dispatched and not yet recorded: how they ended has not been observed"
    if stopped:
        line += f" ({stopped} seen to stop, recorded as completed only if the runtime confirms the stop was the end)"
    return line + "."


def report_path(run: Run, project_root: Path | None = None) -> str | None:
    """The Run's saved output, if it still exists."""
    path = run.deliverable_path
    if not path:
        return None
    if project_root is None:
        return path
    candidate = Path(path)
    candidate = candidate if candidate.is_absolute() else Path(project_root) / candidate
    return path if candidate.exists() else None


def _files(run: Run) -> list[str]:
    try:
        files = json.loads(run.files_touched_json) if run.files_touched_json else []
    except (TypeError, ValueError):
        return []
    return [str(f) for f in files] if isinstance(files, list) else []


def history_line(run: Run, project_root: Path | None = None) -> str:
    """One line for one past Run: when, which Task, how it ended, where to read more."""
    parts = [run.started_ts[:10], f"task `{run.task_id}`", outcome_label(run)]
    report = report_path(run, project_root)
    if report:
        parts.append(f"report: {report}")
    files = _files(run)
    if files:
        shown = ", ".join(files[:_FILES_SHOWN])
        more = f" (+{len(files) - _FILES_SHOWN} more)" if len(files) > _FILES_SHOWN else ""
        parts.append(f"files: {shown}{more}")
    return "- " + " · ".join(parts)


def executor_history(ledger: Ledger, executor_id: str, limit: int = DISPATCH_HISTORY_RUNS) -> list[Run]:
    """The Executor's most recent Runs, newest first."""
    return ledger.get_runs_by_executor(executor_id, limit=limit)


def dispatch_history_block(
    executor: Executor,
    runs: list[Run],
    project_root: Path | None = None,
    *,
    total_runs: int | None = None,
    max_chars: int = DISPATCH_HISTORY_CHARS,
) -> str | None:
    """The history handed to a standing Executor at the start of a dispatch.

    None when the Executor has no past Runs: a new colleague has no history.
    """
    if not runs:
        return None
    total = total_runs if total_runs is not None else len(runs)
    head = [
        f"## Your history on this project as `{executor.alias}` ({executor.role_id})",
        "",
        f"You have worked here before under this identity: {total} earlier Run(s). "
        "Most recent first:",
        "",
    ]
    tail = [
        "",
        "Each report is a file in this project. Read the relevant one before you repeat "
        "or reverse a decision it records.",
    ]
    budget = max_chars - sum(len(line) + 1 for line in head + tail)
    lines: list[str] = []
    for run in runs:
        line = history_line(run, project_root)
        if len(line) + 1 > budget:
            break
        lines.append(line)
        budget -= len(line) + 1
    if not lines:
        return None
    return "\n".join(head + lines + tail)
