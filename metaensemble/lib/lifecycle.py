"""Writing a Run to the Ledger, on evidence.

A pending Run becomes a Ledger row exactly once, when something was observed
that says it is over. This module holds that one write path and the rules
for when each hook may use it.

Three things are kept apart in every row:

- what the agent **reported** about its own work (`reported_outcome`, and the
  report itself, saved as the Run's output);
- what the **runtime** established (`runtime_outcome`): the Run completed
  (its result was delivered, or its stop was confirmed), the runtime reported
  an error, the Run is over and nothing says how it ended, or nothing shows
  that it ended;
- what an independent check **verified** (`verified_state`, from the gate).

`outcome` is the headline and never says more than the evidence: `ok` needs a
Run that completed and whose report claims success. A Run whose end nobody saw
is `unknown`. `interrupted` is kept for a Run that was never seen to stop and
whose session was seen to end.

When each hook writes:

- PostToolUse of the dispatch, any result but a background launch: now.
- SubagentStop: never. A stop is an attempt that another hook may block, so
  it is stored on the pending record and overwritten by a later one.
- Stop (end of a turn): background Runs the runtime no longer lists, having
  listed them before. A stop of such a Run is confirmed as its end when the
  agent's own transcript, read then, ends at that stop: it shows the agent
  finished, and nothing of its work after the stop. A transcript that shows
  the agent carried on, one that stops short of its last message, or one
  that cannot be read, confirms nothing. With no list from the runtime, or
  for an agent no list has shown, nothing confirms a stop either, and the
  Run waits.
- SessionEnd: everything the session still has pending.
- SessionStart: nothing of another session's, short of the horizon. Another
  session starting says nothing about whether this one's agents still run.

Only two things show that a Run completed: its result was delivered, or its
stop was confirmed as above. A stop that was seen and never confirmed
supplies the report, and with it what the agent said about its work. It does
not show the Run completed, however the record is closed afterwards: the Run
may have ended at that stop, or run on. So a record closed any other way never
says `completed`:

- When the runtime showed the Run was over (it is no longer listed, its turn
  ended, its session ended), the runtime outcome is `ended_unobserved` and
  `ended_ts` is "ended by": the Run ended then or earlier.
- When a person (`metaensemble reconcile`) or the horizon closed the record,
  nothing shows the Run ended at all. The runtime outcome is `unknown`, and
  `ended_ts` is only when the record was closed.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from metaensemble.lib import session_index
from metaensemble.lib.file_events import clear_agent_file_events, read_agent_file_events
from metaensemble.lib.ledger import (  # noqa: F401  (the END_* names are re-exported for the hooks)
    END_HORIZON,
    END_NOT_LISTED,
    END_OPERATOR,
    END_SESSION_END,
    END_SUBAGENT_STOP,
    END_TOOL_FAILURE,
    END_TOOL_RESULT,
    END_TURN_ENDED,
    ENDED_AT,
    ENDED_BY,
    OUTCOME_BUDGET_EXCEEDED,
    OUTCOME_FAILED,
    OUTCOME_INTERRUPTED,
    OUTCOME_RECORDING_FAILED,
    OUTCOME_UNKNOWN,
    RUNTIME_COMPLETED,
    RUNTIME_ENDED_UNOBSERVED,
    RUNTIME_FAILED,
    RUNTIME_UNKNOWN,
    TOKENS_ESTIMATE,
    TOKENS_LAST_REQUEST,
    TOKENS_TRANSCRIPT,
    TOKENS_TRANSCRIPT_PARTIAL,
    VERIFIED_NOT_RUN,
    Executor,
    Ledger,
    Run,
    ended_ts_is,
    read_post_task_failed_log_entries,
    recording_failure_reason,
)
from metaensemble.lib.recording import (
    build_deliverable_ref,
    classify_failure_reason,
    classify_outcome,
    estimate_tokens,
    extract_deliverable_path,
)
from metaensemble.lib.runtime_payload import normalize_model_identity
from metaensemble.lib.sidecar import (
    PendingRun,
    delete_pending,
    iter_pending,
    pending_by_agent_id,
    pending_by_tool_use_id,
    pendings_for_session,
    update_pending,
)
from metaensemble.lib.transcript import (
    TranscriptHarvest,
    agent_transcript_path,
    dominant_model,
    walk_transcript,
)

REASON_SESSION_END = "the session ended and the Run had not been seen to stop"
REASON_BUDGET_EXCEEDED = "budget exceeded before the result arrived"
REASON_NOT_LISTED = "the runtime no longer lists the Run and no stop was observed"
REASON_TURN_ENDED = "the turn ended and no result of the dispatch had been recorded"
REASON_HORIZON = "the record was closed at the retention horizon; nothing showed whether or how the Run ended"
REASON_OPERATOR = "the record was closed by `metaensemble reconcile`; nothing showed whether or how the Run ended"

# After a stop that nothing confirmed. The stop is where the report comes
# from; it is never what the outcome is taken from.
_STOP_UNCONFIRMED = "the Run was seen to stop, and nothing confirmed that the stop was its end"
_LISTED_AFTER_STOP = "the runtime listed the Run as running after its last observed stop"
REASON_LISTED_AFTER_STOP = f"{_LISTED_AFTER_STOP}, and its end was not seen"
REASON_CARRIED_ON_AFTER_STOP = (
    "the Run's own transcript shows it at work after its last observed stop, and its end was not seen"
)
REASON_UNREADABLE_AFTER_STOP = (
    "the Run's own transcript could not be read to confirm its last observed stop, and its end was not seen"
)
REASON_UNFINISHED_AFTER_STOP = (
    "the Run's own transcript does not show the agent finished at its last observed stop, and its end was not seen"
)
REASON_SESSION_END_AFTER_STOP = f"the session ended; {_STOP_UNCONFIRMED}"
REASON_SESSION_END_LISTED_AFTER_STOP = f"the session ended; {_LISTED_AFTER_STOP}"
REASON_HORIZON_AFTER_STOP = f"the record was closed at the retention horizon; {_STOP_UNCONFIRMED}"
REASON_HORIZON_LISTED_AFTER_STOP = f"the record was closed at the retention horizon; {_LISTED_AFTER_STOP}"
REASON_OPERATOR_AFTER_STOP = f"the record was closed by `metaensemble reconcile`; {_STOP_UNCONFIRMED}"
REASON_OPERATOR_LISTED_AFTER_STOP = f"the record was closed by `metaensemble reconcile`; {_LISTED_AFTER_STOP}"

# Where a Run's report came from (`deliverable_ref.source`).
SOURCE_HANDBACK = "handback"            # delivered through the hand-back tool
SOURCE_RESULT = "result"                # the dispatch result's own content
SOURCE_LAST_MESSAGE = "last_message"    # the agent's last message at its stop
SOURCE_ERROR = "runtime_error"          # the runtime's error for a failed dispatch

DEFAULT_HORIZON = timedelta(days=7)
_BUDGET_MARKERS = (
    "error_max_budget_usd",
    "reached maximum budget",
    "maximum budget",
    "max_budget_usd",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Evidence:
    """What was observed about how a Run ended."""

    runtime_outcome: str
    end_evidence: str
    ended_ts: str                             # what it stands for follows from `end_evidence`
    report_text: str | None = None
    report_source: str | None = None          # where `report_text` came from
    result: dict[str, Any] | None = None      # the dispatch's own result payload, when there is one
    agent_id: str | None = None
    agent_transcript: str | None = None
    parent_transcript: str | None = None
    session_id: str = ""
    outcome_override: str | None = None       # interrupted, budget_exceeded, recording_failed, unknown
    failure_reason: str | None = None
    gate: dict[str, Any] | None = None        # a gate result computed earlier, at SubagentStop


@dataclass(frozen=True)
class Written:
    """One Run that was written, for callers that report or test the result."""

    run_id: str
    session_id: str
    executor_id: str
    task_id: str
    outcome: str
    reason: str | None
    gate_summary: str | None = None


# --- Finding pending Runs --------------------------------------------------


def candidate_state_dirs(primary: Path | None, session_id: str) -> list[Path]:
    """Project state directories that may hold this session's pending Runs.

    The project the hook resolved comes first. The session index adds any
    project a dispatch named explicitly from another folder.
    """
    dirs: list[Path] = []
    for candidate in ([primary] if primary is not None else []) + session_index.state_dirs(session_id):
        resolved = Path(candidate).resolve(strict=False)
        if resolved not in dirs and resolved.is_dir():
            dirs.append(resolved)
    return dirs


def find_by_tool_use(dirs: Iterable[Path], tool_use_id: str | None) -> tuple[Path, PendingRun] | None:
    if not tool_use_id:
        return None
    for state_dir in dirs:
        pending = pending_by_tool_use_id(state_dir, tool_use_id)
        if pending is not None:
            return state_dir, pending
    return None


def find_by_agent(dirs: Iterable[Path], agent_id: str | None) -> tuple[Path, PendingRun] | None:
    if not agent_id:
        return None
    for state_dir in dirs:
        pending = pending_by_agent_id(state_dir, agent_id)
        if pending is not None:
            return state_dir, pending
    return None


def session_pendings(dirs: Iterable[Path], session_id: str) -> list[tuple[Path, PendingRun]]:
    out: list[tuple[Path, PendingRun]] = []
    for state_dir in dirs:
        out.extend((state_dir, p) for p in pendings_for_session(state_dir, session_id))
    return out


def project_root_of(state_dir: Path, pending: PendingRun) -> Path:
    """The project a pending Run belongs to."""
    recorded = (pending.extra or {}).get("project_root")
    if isinstance(recorded, str) and recorded:
        return Path(recorded)
    state_dir = Path(state_dir)
    if state_dir.name == "state" and state_dir.parent.name == ".metaensemble":
        return state_dir.parent.parent
    # A state directory named by the environment can sit anywhere.
    return state_dir.parent


# --- Reading what a Run did ------------------------------------------------


def _harvest(pending: PendingRun, evidence: Evidence) -> tuple[TranscriptHarvest | None, bool]:
    """Read the Run's transcript. Returns `(harvest, is_the_agents_own)`.

    The subagent's own transcript is read whole: everything in it belongs to
    this Run. Without one, the session's transcript is read for the Run's time
    window, which is exact only for a dispatch the session waited on.
    """
    extra = pending.extra or {}
    parent = evidence.parent_transcript or extra.get("transcript_path")
    own = evidence.agent_transcript
    own_path = Path(str(own)).expanduser() if own else None
    if own_path is None or not own_path.is_file():
        own_path = agent_transcript_path(parent, evidence.agent_id)
    try:
        if own_path is not None and own_path.is_file():
            return walk_transcript(own_path), True
        if parent and evidence.end_evidence == END_TOOL_RESULT:
            return walk_transcript(
                Path(str(parent)).expanduser(),
                after_ts=pending.started_ts,
                before_ts=evidence.ended_ts,
                dispatch_task_id=pending.task_id,
                dispatch_role_id=pending.role_id,
                dispatch_prompt_sha256=extra.get("tool_prompt_sha256"),
                dispatch_started_ts=pending.started_ts,
            ), False
    except Exception:  # nosec B110 - a transcript the reader cannot parse is not evidence
        return None, False
    return None, False


def _relative_files(paths: Iterable[str], project_root: Path) -> list[str]:
    """Paths inside the project, relative to its root, that exist now."""
    root = project_root.resolve(strict=False)
    out: set[str] = set()
    for raw in paths:
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else root / p
        p = p.resolve(strict=False)
        if not p.exists():
            continue
        try:
            out.add(str(p.relative_to(root)))
        except ValueError:
            out.add(str(p))
    return sorted(out)


def files_touched(state_dir: Path, pending: PendingRun, agent_id: str | None,
                  harvest: TranscriptHarvest | None, own_transcript: bool,
                  project_root: Path) -> list[str]:
    """Files this Run's own subagent wrote.

    From the file events that carry the subagent's id, and from its own
    transcript. Writes read out of the session's transcript count only for a
    dispatch the session waited on.
    """
    paths: list[str] = [e.path for e in read_agent_file_events(state_dir, agent_id)]
    if harvest is not None and (own_transcript or not (pending.extra or {}).get("background")):
        paths.extend(harvest.files_touched)
    return _relative_files(paths, project_root)


# --- The gate --------------------------------------------------------------


def manifest_deliverables(manifest_path: str | None) -> list[Path]:
    """Every file a Manifest declares under `expected_deliverables`."""
    if not manifest_path:
        return []
    try:
        from metaensemble.lib.manifest import load_manifest

        manifest = load_manifest(manifest_path)
    except Exception:  # nosec B110 - an unreadable Manifest declares nothing
        return []
    return [Path(e["path"]) for e in manifest.get("expected_deliverables", []) if e.get("path")]


def gate_not_run(reason: str) -> dict[str, Any]:
    return {
        "quality_state": None,
        "findings_json": json.dumps({"axes": [], "reason": reason}),
        "summary": None,
        "verified_state": VERIFIED_NOT_RUN,
    }


def compute_gate(pending: PendingRun, *, state_dir: Path, project_root: Path,
                 touched: list[str]) -> dict[str, Any]:
    """Run the five-axis gate on what the Run produced.

    The files are the Manifest's expected deliverables when it declares any,
    otherwise the files the Run touched. A Run that produced no files has
    nothing to check, and says so.
    """
    from metaensemble.lib.config import load_quality_config
    from metaensemble.lib.cost_gate import GateState
    from metaensemble.lib.quality_gate import build_decision
    from metaensemble.lib.quality_runners import run_all_axes

    files = manifest_deliverables(pending.manifest_path) or [Path(f) for f in touched]
    if not files:
        return gate_not_run("the Run declared no deliverables and touched no files")
    try:
        config = load_quality_config(project_path=project_root / ".metaensemble" / "quality.yaml")
        axes = run_all_axes(files, config, project_root, scratch_dir=state_dir)
        decision = build_decision(axes)
    except Exception as exc:
        return gate_not_run(f"the gate could not run: {exc}")
    findings = {
        "axes": [
            {"name": a.name, "state": a.state.value, "status": a.status,
             "findings": list(a.findings), "raw": a.raw}
            for a in decision.axes
        ],
        "options": list(decision.options),
        "files": [str(f) for f in files],
    }
    ran = any(a.ran for a in decision.axes)
    return {
        "quality_state": decision.state.value if ran else None,
        "findings_json": json.dumps(findings),
        "summary": decision.summary if decision.state != GateState.AUTO else None,
        "verified_state": decision.verified_state,
    }


# --- Saving the output -----------------------------------------------------


def _save_report(project_root: Path, run_id: str, text: str) -> str | None:
    """Save a Run's delivered report under the project's report root.

    Returns the path relative to the project, or None if it could not be
    written. This is what lets a later dispatch or `/relaunch` read what an
    Executor did before.
    """
    try:
        from metaensemble.lib.overlaps import report_root_for_project

        target = project_root / report_root_for_project(project_root) / "runs" / f"{run_id}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text if text.endswith("\n") else text + "\n")
        return str(target.relative_to(project_root))
    except (OSError, ValueError):
        return None


# --- The one write path ----------------------------------------------------


def whole_run_tokens(harvest: TranscriptHarvest, last_request: dict[str, int] | None, *,
                     end_seen: bool = True) -> tuple[dict[str, int], str]:
    """A Run's token figures from the agent's own transcript, and what to call them.

    The transcript is counted once per message. Its total is the Run's when
    three things hold: the Run was seen to end, the transcript shows the
    agent's last message, and the dispatch result, when it reports usage,
    reports the same figures as that message. Nothing is then taken from the
    result.

    A Run whose end was not seen (`end_seen` false) has a floor whatever its
    transcript shows. A transcript that ends on a closing message is all the
    Run has used so far. Nothing shows it is all the Run will use: the stop
    may have been blocked, and the agent may be about to carry on.

    A result that reports other figures than the transcript's last message
    contradicts the claim. The result's `usage` describes the final request,
    so the transcript's last message is then not that request, or not all of
    it. The figure is a floor: what the transcript holds.

    When the transcript does not show the last message, the figure is a floor
    too. Nothing in the result's `usage` says which message it describes, and
    two requests can have the same counts, so the counts cannot settle whether
    the transcript already holds it. What holds either way: the Run used at
    least the transcript's total, with the last message's figures raised to
    the result's where those are higher. That is the whole total if the two
    are one request, and less than it if they are two.
    """
    used = {"tokens_in": harvest.input_tokens, "tokens_out": harvest.output_tokens,
            "cache_read": harvest.cache_read_tokens, "cache_create": harvest.cache_create_tokens}
    last = harvest.last_usage or {}
    recorded_last = {
        "tokens_in": int(last.get("input_tokens") or 0),
        "tokens_out": int(last.get("output_tokens") or 0),
        "cache_read": int(last.get("cache_read_input_tokens") or 0),
        "cache_create": int(last.get("cache_creation_input_tokens") or 0),
    }
    if harvest.turn_ended:
        agrees = last_request is None or all(last_request[key] == recorded_last[key] for key in used)
        return used, (TOKENS_TRANSCRIPT if end_seen and agrees else TOKENS_TRANSCRIPT_PARTIAL)
    if last_request is not None:
        used = {key: used[key] + max(0, last_request[key] - recorded_last[key]) for key in used}
    return used, TOKENS_TRANSCRIPT_PARTIAL


def _usage_tokens(result: dict[str, Any] | None) -> dict[str, int] | None:
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return None
    try:
        return {
            "tokens_in": int(usage.get("input_tokens") or 0),
            "tokens_out": int(usage.get("output_tokens") or 0),
            "cache_read": int(usage.get("cache_read_input_tokens") or 0),
            "cache_create": int(usage.get("cache_creation_input_tokens") or 0),
        }
    except (TypeError, ValueError):
        return None


def write_run(pending: PendingRun, *, state_dir: Path, project_root: Path,
              evidence: Evidence) -> Written | None:
    """Write a pending Run to the Ledger and clear what it left behind.

    Idempotent by `run_id`: if the Run is already recorded, the leftovers are
    cleared and nothing else happens. Returns None in that case.
    """
    from metaensemble import __version__ as writer_version
    from metaensemble.lib.ledger import canonical_migration_sql

    state_dir = Path(state_dir)
    ledger = Ledger(db_path=state_dir / "department.db")
    try:
        ledger.initialize(canonical_migration_sql())
        extra = pending.extra or {}
        agent_id = evidence.agent_id or extra.get("agent_id")
        if ledger.run_exists(pending.run_id):
            _clear(state_dir, pending, agent_id)
            return None

        held = _take_unmatched(state_dir, agent_id)
        held_stop = held.get("stop") or {}
        if not evidence.agent_transcript and held_stop.get("agent_transcript"):
            # The agent's stop, handled before its Run was known, named its transcript.
            evidence = replace(evidence, agent_transcript=held_stop["agent_transcript"])
        harvest, own = _harvest(pending, evidence)
        report, report_source = select_report(
            extra, held, harvest, evidence.report_text, evidence.report_source,
        )
        reported = classify_outcome(report) if report else None

        touched = files_touched(state_dir, pending, agent_id, harvest, own, project_root)

        # Tokens. The dispatch result's `usage` covers the final request only,
        # not the Run: for a Run of three requests it equals the third. The
        # whole-Run total is the agent's own transcript, counted once per
        # message, when that transcript shows the agent's last message and the
        # Run was seen to end. Any other figure from a transcript or a result
        # is a floor, and with neither it is an estimate. The row says which
        # (`whole_run_tokens`).
        last_request = _usage_tokens(evidence.result)
        if harvest is not None and own and harvest.message_count:
            used, tokens_source = whole_run_tokens(
                harvest, last_request, end_seen=ended_ts_is(evidence.end_evidence) == ENDED_AT,
            )
        elif last_request is not None:
            used = last_request
            tokens_source = TOKENS_LAST_REQUEST
        else:
            used = {"tokens_in": pending.estimated_tokens_in, "tokens_out": estimate_tokens(report),
                    "cache_read": harvest.cache_read_tokens if harvest else 0,
                    "cache_create": harvest.cache_create_tokens if harvest else 0}
            tokens_source = TOKENS_ESTIMATE

        # Model: the result, else the transcript, else the requested tier.
        model = normalize_model_identity((evidence.result or {}).get("resolvedModel"))
        model_source = "result" if model else None
        if model is None and harvest is not None:
            model = normalize_model_identity(dominant_model(harvest))
            model_source = "transcript" if model else None
        if model is None:
            model = _statusline_model(pending, evidence.session_id)
            model_source = "statusline" if model else None
        if model is None:
            model = normalize_model_identity(pending.model_tier) or "unknown"
            model_source = "tier_fallback"

        tool_use_json = None
        if harvest is not None and harvest.tool_use:
            tool_use_json = json.dumps([
                {"name": t.name, "count": t.count, "input_tokens": t.total_input_tokens}
                for t in sorted(harvest.tool_use, key=lambda t: t.name)
            ])
        elif agent_id:
            counts: dict[str, int] = {}
            for event in read_agent_file_events(state_dir, agent_id):
                counts[event.tool_name] = counts.get(event.tool_name, 0) + 1
            if counts:
                tool_use_json = json.dumps([
                    {"name": name, "count": count, "input_tokens": 0}
                    for name, count in sorted(counts.items())
                ])

        # The headline never says more than the evidence.
        failure_reason = evidence.failure_reason
        if evidence.outcome_override:
            outcome = evidence.outcome_override
        elif evidence.runtime_outcome == RUNTIME_COMPLETED:
            outcome = reported or OUTCOME_UNKNOWN
            if reported is None and failure_reason is None:
                failure_reason = "the Run delivered no report"
        elif evidence.runtime_outcome == RUNTIME_FAILED:
            outcome = OUTCOME_FAILED
        else:
            outcome = OUTCOME_UNKNOWN
        if outcome == OUTCOME_FAILED and failure_reason is None:
            failure_reason = classify_failure_reason(report)

        # The output: the Executor's own Deliverable if it named one, else the saved report.
        deliverable_path = None
        deliverable_ref = None
        named = extract_deliverable_path(report) if report else None
        if named and _relative_files([named], project_root):
            deliverable_path = named
            deliverable_ref = {"kind": "path", "value": named, "inferred": True}
        elif report:
            saved = _save_report(project_root, pending.run_id, report)
            if saved:
                deliverable_path = saved
                deliverable_ref = {"kind": "report", "value": saved, "len": len(report)}
                if report_source:
                    deliverable_ref["source"] = report_source
        if deliverable_ref is None:
            deliverable_ref = build_deliverable_ref(report, files_touched=tuple(touched))

        # The gate: a result computed at the stop, else now, else recorded as
        # not run. It is recorded only for a Run that was shown to complete: a
        # check that ran at a stop nothing confirmed is not a check of what
        # the Run left behind.
        if evidence.runtime_outcome in (RUNTIME_ENDED_UNOBSERVED, RUNTIME_UNKNOWN):
            gate = gate_not_run("nothing showed the Run completing, so no check is recorded for it")
        elif evidence.gate is not None:
            gate = evidence.gate
        elif evidence.runtime_outcome == RUNTIME_COMPLETED and outcome in ("ok", "partial"):
            gate = compute_gate(pending, state_dir=state_dir, project_root=project_root, touched=touched)
        else:
            gate = gate_not_run(f"the Run did not finish with a reported success (outcome: {outcome})")

        role = ledger.get_role(pending.role_id)
        run = Run(
            run_id=pending.run_id,
            executor_id=pending.executor_id,
            task_id=pending.task_id,
            model=model,
            tokens_in=used["tokens_in"],
            tokens_out=used["tokens_out"],
            window_id=pending.window_id,
            started_ts=pending.started_ts,
            ended_ts=evidence.ended_ts,
            outcome=outcome,
            brief_in_path=pending.brief_in_path,
            brief_out_path=None,
            deliverable_path=deliverable_path,
            failure_reason=failure_reason,
            quality_state=gate.get("quality_state"),
            quality_findings_json=gate.get("findings_json"),
            role_version=role.version if role else None,
            requested_model_tier=normalize_model_identity(pending.model_tier),
            model_source=model_source,
            deliverable_ref_json=json.dumps(deliverable_ref) if deliverable_ref else None,
            files_touched_json=json.dumps(touched) if touched else None,
            tool_use_json=tool_use_json,
            review_findings_json=gate.get("findings_json") if gate.get("quality_state") else None,
            cache_read_tokens=used["cache_read"],
            cache_create_tokens=used["cache_create"],
            reported_outcome=reported,
            runtime_outcome=evidence.runtime_outcome,
            verified_state=gate.get("verified_state") or VERIFIED_NOT_RUN,
            end_evidence=evidence.end_evidence,
            end_exact=1 if ended_ts_is(evidence.end_evidence) == ENDED_AT else 0,
            tokens_source=tokens_source,
            writer_version=str(writer_version),
            runtime_version=harvest.runtime_version if harvest else None,
            agent_id=agent_id,
            session_id=pending.session_id or evidence.session_id or None,
            tool_use_id=extra.get("tool_use_id") or None,
        )
        ledger.append_run(run)

        existing = ledger.get_executor(pending.executor_id)
        if existing:
            ledger.upsert_executor(Executor(
                executor_id=existing.executor_id,
                alias=existing.alias,
                role_id=existing.role_id,
                parent_executor_id=existing.parent_executor_id,
                created_ts=existing.created_ts,
                last_seen_ts=run.ended_ts,
                status=existing.status,
            ))
        if outcome in ("ok", "partial"):
            ledger.update_task_status(pending.task_id, "done")
    finally:
        ledger.close()

    _clear(state_dir, pending, agent_id)
    return Written(
        run_id=pending.run_id, session_id=pending.session_id, executor_id=pending.executor_id,
        task_id=pending.task_id, outcome=outcome, reason=failure_reason,
        gate_summary=gate.get("summary"),
    )


def _statusline_model(pending: PendingRun, session_id: str) -> str | None:
    try:
        from metaensemble.lib.native_state import load_native_rate_limits

        native = load_native_rate_limits()
    except Exception:  # nosec B110
        return None
    if (
        native is not None and native.is_fresh and native.model and native.session_id
        and native.session_id in {pending.session_id, session_id}
    ):
        return normalize_model_identity(native.model)
    return None


def _clear(state_dir: Path, pending: PendingRun, agent_id: str | None) -> None:
    """Remove what a written Run left behind."""
    delete_pending(state_dir, pending.run_id)
    clear_agent_file_events(state_dir, agent_id)
    _take_unmatched(state_dir, agent_id)
    if pending.session_id and not pendings_for_session(state_dir, pending.session_id):
        session_index.discard(pending.session_id, state_dir)


# --- Observations that arrive before their Run is known ----------------------
#
# A stop, or a handed-back report, can be handled before the event that ties
# its agent to a Run. For a dispatch the session waits on, that is the normal
# order: the stop and any hand-back come first, and the result, which names the
# agent, comes last. For a background launch it happens when the stop is
# handled before the launch is recorded. Either way the observation is held
# beside the session's pending Runs, under the agent's id, and used when the
# Run it belongs to is known.


def _unmatched_dir(state_dir: Path) -> Path:
    from metaensemble.lib.sidecar import pending_dir

    return pending_dir(state_dir) / "unmatched"


def _unmatched_path(state_dir: Path, agent_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(agent_id))
    return _unmatched_dir(state_dir) / f"{safe}.json"


def _read_unmatched(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _hold_unmatched(dirs: Iterable[Path], session_id: str, agent_id: str, **observed: Any) -> bool:
    """Keep an observation (`stop=...` or `report=...`) until its Run is known.

    Nothing is held when the session has no Run waiting to be tied to an
    agent: the observation is then not one of ours. A later observation of the
    same kind replaces the earlier one.
    """
    held = False
    seen: set[Path] = set()
    for state_dir, pending in session_pendings(dirs, session_id):
        if (pending.extra or {}).get("agent_id") or Path(state_dir) in seen:
            continue
        seen.add(Path(state_dir))
        target = _unmatched_path(state_dir, agent_id)
        try:
            data = _read_unmatched(target)
            data.update({"session_id": session_id, "agent_id": agent_id, **observed})
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(target)
            held = True
        except OSError:
            continue
    return held


def _take_unmatched(state_dir: Path, agent_id: str | None) -> dict[str, Any]:
    """Remove and return what is held for this agent: `stop` and/or `report`."""
    if not agent_id:
        return {}
    path = _unmatched_path(state_dir, agent_id)
    data = _read_unmatched(path)
    try:
        path.unlink()
    except OSError:
        pass
    out: dict[str, Any] = {}
    stop = data.get("stop")
    if isinstance(stop, dict) and stop.get("ts"):
        out["stop"] = stop
    report = data.get("report")
    if isinstance(report, dict) and isinstance(report.get("text"), str) and report["text"].strip():
        out["report"] = report
    return out


def _drop_unmatched(state_dir: Path, *, session_id: str | None = None,
                    older_than: datetime | None = None) -> None:
    """Discard observations of a session that is over, or that nothing claimed in time."""
    directory = _unmatched_dir(state_dir)
    if not directory.is_dir():
        return
    for path in directory.glob("*.json"):
        data = _read_unmatched(path)
        if session_id is not None and data.get("session_id") != session_id:
            continue
        if older_than is not None:
            stamps = [
                _parse_ts((data.get(key) or {}).get("ts")) for key in ("stop", "report")
                if isinstance(data.get(key), dict)
            ]
            newest = max((stamp for stamp in stamps if stamp is not None), default=None)
            if newest is not None and newest > older_than:
                continue
        try:
            path.unlink()
        except OSError:
            pass


def _parse_ts(raw: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# --- Observations stored on the pending record -----------------------------


def bind_agent(state_dir: Path, pending: PendingRun, agent_id: str) -> None:
    """Record that the runtime launched this Run in the background as `agent_id`.

    A stop or a handed-back report that was handled before this launch is
    attached now, so the Run is the same whichever event was handled first.
    """
    updates: dict[str, Any] = {"agent_id": agent_id, "background": True}
    held = _take_unmatched(state_dir, agent_id)
    extra = pending.extra or {}
    for key in ("stop", "report"):
        if key in held and not extra.get(key):
            updates[key] = held[key]
    if (held.get("stop") or {}).get("listed"):
        updates["seen_listed"] = True
    update_pending(state_dir, pending.run_id, **updates)


def mark_background(state_dir: Path, pending: PendingRun) -> None:
    """Record that the runtime launched this Run in the background and did not
    say as which agent.

    The Run is not one the session waits on, so a turn ending shows nothing
    about it. Its agent cannot be looked up in the runtime's list either, and
    a stop cannot be tied to it. Only the session's end will show it is over.
    """
    update_pending(state_dir, pending.run_id, background=True)


def record_report(dirs: Iterable[Path], agent_id: str | None, text: str | None,
                  session_id: str = "") -> bool:
    """Store a report a subagent handed back. Returns True if it was stored.

    The report goes on the pending Run tied to the agent. When no Run is tied
    to it yet, which is always the case for a dispatch the session waits on,
    it is held until the Run is known. A later hand-back replaces an earlier one.
    """
    if not agent_id or not isinstance(text, str) or not text.strip():
        return False
    dirs = list(dirs)
    observed = {"ts": _now(), "text": text}
    found = find_by_agent(dirs, agent_id)
    if found is None:
        return bool(session_id) and _hold_unmatched(dirs, session_id, str(agent_id), report=observed)
    state_dir, pending = found
    update_pending(state_dir, pending.run_id, report=observed)
    return True


def select_report(extra: dict[str, Any], held: dict[str, Any] | None,
                  harvest: TranscriptHarvest | None, delivered: str | None,
                  delivered_source: str | None) -> tuple[str, str | None]:
    """Which text is the Run's report, and where it came from.

    A subagent that uses the hand-back tool delivers its report through that
    call. What the runtime then returns as the result's content, and as the
    last message at its stop, is a short note or closing text and not the
    report. So a handed-back report wins whenever one is known: stored by the
    hook, held until the agent was known, or read from the agent's own
    transcript. The same rule applies however the Run ended.
    """
    stored = extra.get("report") if isinstance(extra.get("report"), dict) else {}
    waiting = (held or {}).get("report") if isinstance((held or {}).get("report"), dict) else {}
    for candidate in (stored.get("text"), waiting.get("text"),
                      harvest.handback_report if harvest is not None else None):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip(), SOURCE_HANDBACK
    text = (delivered or "").strip()
    return text, (delivered_source if text else None)


def record_stop(dirs: Iterable[Path], *, agent_id: str | None, last_message: str | None,
                agent_transcript: str | None, stop_hook_active: bool = False,
                session_id: str = "", background_tasks: Any = None) -> str | None:
    """Store a stop attempt on a background Run's pending record.

    Nothing is written to the Ledger: another hook may block the stop, and the
    subagent then carries on. A later stop overwrites this one. The gate runs
    here, in the subagent's own time, so the result is ready when the Run is
    written. Returns the gate's summary to surface, if any.

    `background_tasks` is the runtime's list of work in flight, which the
    stop event carries too. When it shows this agent, the record notes that
    (see `settle_turn`).

    A stop for an agent no pending Run is tied to yet is held until the Run
    is known (see `bind_agent`).
    """
    dirs = list(dirs)
    observed = {"ts": _now(), "last_message": last_message or "", "agent_transcript": agent_transcript,
                "stop_hook_active": bool(stop_hook_active)}
    listed = _agents_listed(background_tasks)
    on_the_list = bool(agent_id) and listed is not None and str(agent_id) in listed
    if on_the_list:
        observed["listed"] = True
    found = find_by_agent(dirs, agent_id)
    if found is None:
        if agent_id and session_id:
            _hold_unmatched(dirs, session_id, str(agent_id), stop=observed)
        return None
    state_dir, pending = found
    project_root = project_root_of(state_dir, pending)
    extra = pending.extra or {}

    probe = Evidence(runtime_outcome=RUNTIME_COMPLETED, end_evidence=END_SUBAGENT_STOP,
                     ended_ts=observed["ts"], agent_id=agent_id,
                     agent_transcript=agent_transcript)
    harvest, own = _harvest(pending, probe)
    report, _source = select_report(extra, None, harvest, last_message, SOURCE_LAST_MESSAGE)
    reported = classify_outcome(report) if report else None
    if reported in ("ok", "partial"):
        touched = files_touched(state_dir, pending, agent_id, harvest, own, project_root)
        gate = compute_gate(pending, state_dir=state_dir, project_root=project_root, touched=touched)
    else:
        gate = gate_not_run(f"the Run did not finish with a reported success (outcome: {reported or 'unknown'})")

    update_pending(state_dir, pending.run_id, stop=observed, gate=gate,
                   **({"seen_listed": True} if on_the_list else {}))
    return gate.get("summary")


def _stop_of(pending: PendingRun) -> dict[str, Any] | None:
    stop = (pending.extra or {}).get("stop")
    return stop if isinstance(stop, dict) and stop.get("ts") else None


def _listed_after(stop: dict[str, Any]) -> bool:
    """True when the runtime listed the agent as running after this stop was recorded."""
    return bool(stop.get("seen_running_after"))


def _note_listed(state_dir: Path, pending: PendingRun, stop: dict[str, Any] | None) -> None:
    """The runtime's list shows the agent at the end of a turn.

    The record notes that the list has shown this agent: only then does its
    absence from a later list say anything (see `settle_turn`).

    If a stop of the agent is on record, either that stop did not end the Run,
    or the list was drawn up a moment before the stop was. Nothing here can
    tell the two apart, and no margin of seconds is taken to decide it. The
    record keeps the fact. From then on this stop cannot be confirmed as the
    Run's end: only a later one can.
    """
    notes: dict[str, Any] = {}
    if not (pending.extra or {}).get("seen_listed"):
        notes["seen_listed"] = True
    if stop is not None and not _listed_after(stop):
        notes["stop"] = {**stop, "seen_running_after": datetime.now(timezone.utc).isoformat()}
    if notes:
        update_pending(state_dir, pending.run_id, **notes)


def _why_not_the_end(pending: PendingRun, stop: dict[str, Any], *, session_id: str) -> str | None:
    """None when the agent's own transcript shows this stop was where it ended.
    Otherwise the reason the stop cannot be confirmed.

    A stop that another hook blocks is followed, in the agent's transcript, by
    what the hook told it and then by its further messages (observed on
    Claude Code 2.1.337). If no later stop was recorded, the stop on record
    was not the Run's end, and nothing shows how the Run ended.

    Two things show that the agent carried on. The transcript ends with the
    turn reopened: something was said to the agent after it had finished, and
    it has not finished since. That holds whatever the clocks say, since the
    stop on record is the last one seen and so no later than the transcript's
    last ending. Or the transcript holds work stamped after the stop, which
    also covers an agent that finished again without that later stop being
    seen.

    Both are needed. On Claude Code 2.1.337 the runtime stamps what the hook
    told the agent as soon as that hook answers, which is before this
    framework's own hook has taken the time of the stop. It sends the agent's
    next request only once every hook of the stop has finished, so whatever
    the agent does next is stamped after that time.

    The stop is confirmed only on what the transcript shows: that the agent
    finished (its last message asked for nothing more) and that none of its
    work follows the stop. With no transcript of the agent's own, or one
    with no time on its records, neither sign can be looked for, and a stop
    that another hook blocked cannot be told from one that was the end. A
    transcript that stops short of the agent's last message does not hold
    the end the stop reported, so it cannot show what followed it either.
    Such stops are not confirmed.
    """
    probe = Evidence(runtime_outcome=RUNTIME_COMPLETED, end_evidence=END_SUBAGENT_STOP, ended_ts=str(stop["ts"]),
                     agent_id=(pending.extra or {}).get("agent_id"), agent_transcript=stop.get("agent_transcript"),
                     session_id=session_id)
    harvest, own = _harvest(pending, probe)
    if harvest is None or not own:
        return REASON_UNREADABLE_AFTER_STOP
    if harvest.turn_reopened:
        return REASON_CARRIED_ON_AFTER_STOP
    stopped = _parse_ts(stop.get("ts"))
    last = _parse_ts(harvest.last_activity_ts.replace("Z", "+00:00")) if harvest.last_activity_ts else None
    if stopped is None or last is None:
        return REASON_UNREADABLE_AFTER_STOP
    if last > stopped:
        return REASON_CARRIED_ON_AFTER_STOP
    if not harvest.turn_ended or not harvest.message_count:
        return REASON_UNFINISHED_AFTER_STOP
    return None


def _evidence_from_stop(pending: PendingRun, *, session_id: str) -> Evidence | None:
    """Evidence for a background Run whose stop was confirmed: it was seen to
    stop, at a later turn end of its own session the runtime no longer lists
    it, having never listed it in between, and its own transcript, read at
    that turn end, ends at that stop."""
    stop = _stop_of(pending)
    if stop is None:
        return None
    extra = pending.extra or {}
    return Evidence(
        runtime_outcome=RUNTIME_COMPLETED,
        end_evidence=END_SUBAGENT_STOP,
        ended_ts=str(stop["ts"]),
        report_text=stop.get("last_message") or None,
        report_source=SOURCE_LAST_MESSAGE,
        agent_id=extra.get("agent_id"),
        agent_transcript=stop.get("agent_transcript"),
        session_id=session_id,
        gate=extra.get("gate") if isinstance(extra.get("gate"), dict) else None,
    )


def _budget_or_recording_cause(state_dir: Path, pending: PendingRun) -> tuple[str, str] | None:
    """A more specific cause for a Run that never returned, when one is on record."""
    log_path = Path(state_dir).parent / "hooks" / "log.jsonl"
    matches = [e for e in read_post_task_failed_log_entries(log_path) if e.run_id == pending.run_id]
    if matches:
        return OUTCOME_RECORDING_FAILED, recording_failure_reason(matches[-1])
    extra = pending.extra or {}
    transcript = extra.get("transcript_path") or extra.get("parent_transcript_path")
    if transcript:
        try:
            text = Path(str(transcript)).expanduser().read_text(errors="ignore")[-1_000_000:].lower()
        except OSError:
            text = ""
        if any(marker in text for marker in _BUDGET_MARKERS):
            return OUTCOME_BUDGET_EXCEEDED, REASON_BUDGET_EXCEEDED
    return None


def _unobserved(state_dir: Path, pending: PendingRun, *, session_id: str, end_evidence: str,
                outcome: str, reason: str, after_stop: str | None = None,
                listed_after_stop: str | None = None) -> Evidence:
    """Evidence for a Run whose record is closed although nobody saw it end.

    `outcome` and `reason` are for a Run that was never seen to stop. One that
    was, and whose stop nothing confirmed, is `unknown` whatever closes the
    record: it may have ended at that stop, or run on. The reason is then
    `after_stop`, or `listed_after_stop` when the runtime listed the Run as
    running after that stop. What the agent said at the stop is kept as the
    Run's output, and so as what it reported. The outcome is never taken
    from it.

    What the runtime established follows from the evidence. If the runtime
    showed the Run was over, it ended, unobserved, by now. If a person or the
    horizon closed the record, nothing shows that it ended, and the time
    written is only when the record was closed.
    """
    stop = _stop_of(pending)
    report_text = agent_transcript = None
    if stop is not None:
        outcome = OUTCOME_UNKNOWN
        reason = (listed_after_stop if _listed_after(stop) else after_stop) or reason
        report_text = stop.get("last_message") or None
        agent_transcript = stop.get("agent_transcript")
    cause = _budget_or_recording_cause(state_dir, pending)
    if cause is not None:
        outcome, reason = cause
    return Evidence(
        runtime_outcome=RUNTIME_ENDED_UNOBSERVED if ended_ts_is(end_evidence) == ENDED_BY else RUNTIME_UNKNOWN,
        end_evidence=end_evidence,
        ended_ts=_now(),
        report_text=report_text,
        report_source=SOURCE_LAST_MESSAGE if report_text else None,
        agent_id=(pending.extra or {}).get("agent_id"),
        agent_transcript=agent_transcript,
        session_id=session_id,
        outcome_override=outcome,
        failure_reason=reason,
    )


def _quarantine(state_dir: Path, pending: PendingRun, exc: Exception) -> None:
    """Set aside a pending record that cannot be written to the Ledger.

    A record the Ledger refuses (a broken reference, a corrupt field) would
    otherwise fail again at every hook that looks at it. It is moved to
    `pending/quarantine/`, where it is kept for inspection and no longer
    scanned, and the reason is logged.
    """
    from metaensemble.lib.sidecar import pending_dir

    source = pending_dir(state_dir) / f"{pending.run_id}.json"
    moved_to: Path | None = None
    try:
        target_dir = pending_dir(state_dir) / "quarantine"
        target_dir.mkdir(parents=True, exist_ok=True)
        moved_to = target_dir / source.name
        source.replace(moved_to)
    except OSError:
        moved_to = None
    try:
        from metaensemble.hooks._common import log_error

        log_error(
            "pending-run-quarantined" if moved_to is not None else "pending-run-write-failed",
            str(exc),
            {"run_id": pending.run_id, "quarantine_path": str(moved_to) if moved_to else None},
        )
    except Exception:  # nosec B110 - logging must never break settlement
        pass


def _write_or_quarantine(pending: PendingRun, *, state_dir: Path, project_root: Path,
                         evidence: Evidence) -> Written | None:
    try:
        return write_run(pending, state_dir=state_dir, project_root=project_root, evidence=evidence)
    except Exception as exc:
        _quarantine(state_dir, pending, exc)
        return None


# --- When each hook may write ----------------------------------------------


def _agents_listed(background_tasks: Any) -> set[str] | None:
    """The ids on the runtime's list of work in flight, or None when the list
    cannot be used to show that an agent is gone.

    That is the case when the runtime sent no list, and when an entry on it
    carries no id the hooks can read: an agent could then be on the list
    without being recognized, and its absence would be a guess.
    """
    if not isinstance(background_tasks, list):
        return None
    ids = [str(task["id"]) for task in background_tasks if isinstance(task, dict) and task.get("id")]
    return set(ids) if len(ids) == len(background_tasks) else None


def settle_turn(dirs: Iterable[Path], session_id: str, background_tasks: Any) -> list[Written]:
    """The end of a turn (Stop).

    `background_tasks` is the runtime's own list of what is still in flight.
    A background Run it lists is left pending, and if a stop of that Run is on
    record, the record notes that it was listed afterwards. A Run it no longer
    lists, having listed it before, is over. Its last stop is confirmed as its
    end when no such listing followed that stop and the agent's own transcript
    ends there: it can be read, shows the agent finished, and shows no work
    of the agent after the stop. Otherwise the Run ended without being seen
    to.

    The runtime cannot always be asked: the list is absent, an entry in it
    carries no id the hooks can read, the runtime never said which agent a
    Run is, or no list has ever shown this agent, so that nothing says the
    list would. The list then cannot show that the agent is gone. A stop alone
    does not show that a Run ended either, so such Runs wait for the session
    to end. For a dispatch the session waited on that is still pending here,
    no result was recorded.
    """
    listed = _agents_listed(background_tasks)
    written: list[Written] = []
    for state_dir, pending in session_pendings(dirs, session_id):
        extra = pending.extra or {}
        project_root = project_root_of(state_dir, pending)
        evidence: Evidence | None = None
        if extra.get("background"):
            if listed is None or not extra.get("agent_id"):
                continue
            stop = _stop_of(pending)
            if extra.get("agent_id") in listed:
                _note_listed(state_dir, pending, stop)
                continue
            if not extra.get("seen_listed"):
                # No list has shown this agent, so nothing says this runtime's
                # list would. Its absence from this one shows nothing.
                continue
            why_not = None
            if stop is not None and not _listed_after(stop):
                why_not = _why_not_the_end(pending, stop, session_id=session_id)
                if why_not is None:
                    evidence = _evidence_from_stop(pending, session_id=session_id)
            if evidence is None:
                evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_NOT_LISTED,
                                       outcome=OUTCOME_UNKNOWN, reason=REASON_NOT_LISTED,
                                       after_stop=why_not, listed_after_stop=REASON_LISTED_AFTER_STOP)
        else:
            evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_TURN_ENDED,
                                   outcome=OUTCOME_UNKNOWN, reason=REASON_TURN_ENDED)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root, evidence=evidence)
        if result is not None:
            written.append(result)
    return written


def settle_session_end(dirs: Iterable[Path], session_id: str) -> list[Written]:
    """The session was seen to end. Everything it still has pending is over.

    That is all a session's end shows: its Runs are over, by now. A Run that
    was never seen to stop is recorded as interrupted. A Run that was seen to
    stop keeps the report of that stop and is recorded as `unknown`: the
    session ending does not show the stop was the Run's end, or that it
    completed. No gate runs here.
    """
    dirs = list(dirs)
    written: list[Written] = []
    for state_dir, pending in session_pendings(dirs, session_id):
        evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_SESSION_END,
                               outcome=OUTCOME_INTERRUPTED, reason=REASON_SESSION_END,
                               after_stop=REASON_SESSION_END_AFTER_STOP,
                               listed_after_stop=REASON_SESSION_END_LISTED_AFTER_STOP)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root_of(state_dir, pending),
                           evidence=evidence)
        if result is not None:
            written.append(result)
    for state_dir in dirs:
        _drop_unmatched(state_dir, session_id=session_id)
    session_index.clear(session_id)
    return written


def _age(pending: PendingRun, now: datetime) -> timedelta:
    try:
        started = datetime.fromisoformat(pending.started_ts)
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return timedelta(0)
    return now - started


def horizon_for(project_root: Path | None) -> timedelta:
    """How long a pending Run's record is kept open before it is closed as `unknown`.

    `lifecycle.unresolved_horizon_days` in the project's or the user's
    `budgets.yaml`; seven days when unset. It is a retention setting: how long
    to wait for evidence. Reaching it is not evidence that the Run ended.
    """
    from metaensemble.lib.config import _load_yaml_if_exists

    days: Any = None
    for path in ([project_root / ".metaensemble" / "budgets.yaml"] if project_root else []) + [
        Path.home() / ".metaensemble" / "budgets.yaml"
    ]:
        try:
            value = (_load_yaml_if_exists(path).get("lifecycle") or {}).get("unresolved_horizon_days")
        except Exception:  # nosec B110 - a malformed config file must not stop a hook
            value = None
        if value is not None:
            days = value
            break
    try:
        return timedelta(days=float(days)) if days is not None else DEFAULT_HORIZON
    except (TypeError, ValueError):
        return DEFAULT_HORIZON


def settle_stale(state_dir: Path, *, current_session: str = "", now: datetime | None = None,
                 horizon: timedelta | None = None) -> tuple[list[Written], list[PendingRun]]:
    """Other sessions' pending Runs, looked at when a session starts.

    Another session starting says nothing about whether those Runs are still
    going: the session they belong to may be open in another window. So
    nothing is written here before the horizon, whether or not a stop was
    seen. A stop is an attempt, and only the Run's own session can confirm it.

    Past the horizon the record is closed as `unknown`. The horizon is how
    long a record is kept open, not a sign that the Run ended: the report of a
    stop that was seen is kept, the outcome is not taken from it, and the time
    written is when the record was closed. Nothing runs on a timer. This is
    looked at when a session starts in the project, so a record past the
    horizon stays open until then. Returns `(written, still_unresolved)`.
    """
    now = now or datetime.now(timezone.utc)
    state_dir = Path(state_dir)
    written: list[Written] = []
    unresolved: list[PendingRun] = []
    _drop_unmatched(state_dir, older_than=now - (horizon if horizon is not None else DEFAULT_HORIZON))
    for pending in iter_pending(state_dir):
        if current_session and pending.session_id == current_session:
            continue
        project_root = project_root_of(state_dir, pending)
        limit = horizon if horizon is not None else horizon_for(project_root)
        if _age(pending, now) <= limit:
            unresolved.append(pending)
            continue
        evidence = _unobserved(state_dir, pending, session_id=pending.session_id, end_evidence=END_HORIZON,
                               outcome=OUTCOME_UNKNOWN, reason=REASON_HORIZON,
                               after_stop=REASON_HORIZON_AFTER_STOP,
                               listed_after_stop=REASON_HORIZON_LISTED_AFTER_STOP)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root, evidence=evidence)
        if result is not None:
            written.append(result)
    return written, unresolved


def settle_by_operator(state_dir: Path, *, older_than: timedelta = timedelta(0),
                       now: datetime | None = None, dry_run: bool = False) -> list[Written]:
    """`metaensemble reconcile`: a person closes the pending records.

    A person asking is not evidence of how a Run ended, or that it has. Every
    record closed here is `unknown`, and the time written is when it was
    closed. A Run that was seen to stop keeps the report of that stop, and
    what it reported; its outcome is not taken from it.
    """
    now = now or datetime.now(timezone.utc)
    state_dir = Path(state_dir)
    written: list[Written] = []
    for pending in iter_pending(state_dir):
        if _age(pending, now) < older_than:
            continue
        if dry_run:
            written.append(Written(run_id=pending.run_id, session_id=pending.session_id,
                                   executor_id=pending.executor_id, task_id=pending.task_id,
                                   outcome=OUTCOME_UNKNOWN, reason=REASON_OPERATOR))
            continue
        evidence = _unobserved(state_dir, pending, session_id=pending.session_id, end_evidence=END_OPERATOR,
                               outcome=OUTCOME_UNKNOWN, reason=REASON_OPERATOR,
                               after_stop=REASON_OPERATOR_AFTER_STOP,
                               listed_after_stop=REASON_OPERATOR_LISTED_AFTER_STOP)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root_of(state_dir, pending),
                           evidence=evidence)
        if result is not None:
            written.append(result)
    return written
