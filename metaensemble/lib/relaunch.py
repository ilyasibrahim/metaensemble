"""Cross-session relaunch context preparation.

Implements ARCHITECTURE.md §14. Given an Executor alias, builds the context
the Coordinator needs to spawn a fresh Run under the same Executor identity:
the Executor's recorded history, a summary of its most recent report, and
the lineage of related Executors. In `--full` mode the reports themselves
are included.

The history is what the Ledger and the project hold: each past Run's outcome,
how far it was verified, the files it touched, and the report it delivered,
saved under the project's report root. Cheap relaunch is the default. `--full`
is opt-in and pays a cost proportional to the Executor's Run history length.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from metaensemble.lib.continuity import history_line, outcome_label, report_path
from metaensemble.lib.dispatch import _extract_summary  # intentional reuse of the summary extractor
from metaensemble.lib.ledger import Executor, Ledger, Run

CHEAP_HISTORY_RUNS = 8
FULL_HISTORY_RUNS = 50
FULL_REPORTS_SHOWN = 5


@dataclass(frozen=True)
class RelaunchContext:
    """The reconstructed context for spawning a new Run under an existing Executor."""

    executor: Executor
    role_id: str
    last_run: Run | None
    last_deliverable_summary: str | None
    last_deliverable_full: str | None
    # A Brief is loaded when a Run recorded one. Runs written by the hooks do
    # not record Briefs; the fields are kept so a recorded one is never dropped.
    last_brief_in: dict | None = None
    last_brief_out: dict | None = None
    related_executors: list[Executor] = field(default_factory=list)
    history_length: int = 0
    full: bool = False
    history: list[Run] = field(default_factory=list)
    project_root: Path | None = None
    reports: list[tuple[Run, str]] = field(default_factory=list)


def _load_json_file(path: str | None, project_root: Path | None = None) -> dict | None:
    text = _load_text_file(path, project_root)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _load_text_file(path: str | None, project_root: Path | None = None) -> str | None:
    """Read a recorded output. Relative paths are relative to the project."""
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute() and project_root is not None:
        p = Path(project_root) / p
    if not p.exists():
        return None
    try:
        return p.read_text()
    except OSError:
        return None


def _find_related_executors(ledger: Ledger, executor: Executor, limit: int = 50) -> list[Executor]:
    """Executors that share a parent_executor_id with this one, or are this Executor's parent.

    The lineage in MetaEnsemble's data model is the `parent_executor_id` field
    on `executors`. Related Executors are the parent (if any) and the siblings
    that share that parent.
    """
    return ledger.get_related_executors(executor, limit=limit)


def prepare_relaunch(
    ledger: Ledger, alias: str, full: bool = False, project_root: Path | None = None
) -> RelaunchContext | None:
    """Build the context needed to relaunch an Executor by alias.

    Args:
        ledger: open Ledger.
        alias: short Executor alias (e.g. `arch-7b3`).
        full: when True, load a longer history and the text of the most recent
              reports. When False (default), load the recent history and a
              summary of the most recent report.
        project_root: the adopted project, so that recorded report paths,
              which are relative to it, can be read.

    Returns:
        A RelaunchContext for the Coordinator to compose the resumption
        prompt, or None if no Executor matches the alias.
    """
    executor = ledger.get_executor_by_alias(alias)
    if executor is None:
        return None

    history_count = ledger.count_runs_by_executor(executor.executor_id)
    runs = ledger.get_runs_by_executor(
        executor.executor_id, limit=FULL_HISTORY_RUNS if full else CHEAP_HISTORY_RUNS
    )
    related = _find_related_executors(ledger, executor, limit=10)

    last_run = runs[0] if runs else None
    last_text = _load_text_file(last_run.deliverable_path, project_root) if last_run else None
    reports: list[tuple[Run, str]] = []
    if full:
        for run in runs[:FULL_REPORTS_SHOWN]:
            text = _load_text_file(run.deliverable_path, project_root)
            if text:
                reports.append((run, text))

    return RelaunchContext(
        executor=executor,
        role_id=executor.role_id,
        last_run=last_run,
        last_deliverable_summary=_extract_summary(last_text) if last_text else None,
        last_deliverable_full=last_text if full else None,
        last_brief_in=_load_json_file(last_run.brief_in_path, project_root) if last_run else None,
        last_brief_out=_load_json_file(last_run.brief_out_path, project_root) if last_run else None,
        related_executors=related,
        history_length=history_count,
        full=full,
        history=runs,
        project_root=project_root,
        reports=reports,
    )


def render_relaunch_context(ctx: RelaunchContext) -> str:
    """Render a RelaunchContext as Markdown for the Coordinator or Principal to read."""
    lines = [
        f"## Relaunch context — `{ctx.executor.alias}`",
        "",
        f"- Role: `{ctx.role_id}`",
        f"- Executor ID: `{ctx.executor.executor_id}`",
        f"- Status: {ctx.executor.status}",
        f"- Created: {ctx.executor.created_ts[:19]}",
        f"- Last seen: {ctx.executor.last_seen_ts[:19]}",
        f"- History: {ctx.history_length} prior Run(s){' (full)' if ctx.full else ''}",
    ]
    if ctx.related_executors:
        lines.append("- Related Executors: " + ", ".join(
            f"`{e.alias}`" for e in ctx.related_executors[:5]
        ))

    if ctx.last_run is None:
        lines.append("")
        lines.append("No prior Runs recorded for this Executor.")
        return "\n".join(lines)

    lines.append("")
    lines.append(f"### Last Run `{ctx.last_run.run_id[:8]}...`")
    lines.append(f"- Outcome: {outcome_label(ctx.last_run)}")
    lines.append(f"- Tokens: {ctx.last_run.tokens_in:,} in / {ctx.last_run.tokens_out:,} out")
    lines.append(f"- Window: {ctx.last_run.window_id}")
    last_report = report_path(ctx.last_run, ctx.project_root)
    if last_report:
        lines.append(f"- Report: {last_report}")

    if ctx.history:
        shown = len(ctx.history)
        more = f" of {ctx.history_length}" if ctx.history_length > shown else ""
        lines.append("")
        lines.append(f"### History ({shown}{more} Run(s), most recent first)")
        lines.append("")
        lines.extend(history_line(run, ctx.project_root) for run in ctx.history)

    for title, brief in (("Brief in", ctx.last_brief_in), ("Brief out", ctx.last_brief_out)):
        if brief:
            lines.append("")
            lines.append(f"### Most recent {title}")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(brief, indent=2))
            lines.append("```")

    if ctx.last_deliverable_summary:
        lines.append("")
        lines.append("### Most recent report (summary)")
        lines.append("")
        lines.append(ctx.last_deliverable_summary)

    if ctx.full:
        for run, text in ctx.reports:
            lines.append("")
            lines.append(f"### Report of Run `{run.run_id[:8]}...` ({run.started_ts[:10]})")
            lines.append("")
            lines.append(text.rstrip())

    return "\n".join(lines)
