"""Writing a Run to the Ledger, on evidence.

A pending Run becomes a Ledger row exactly once, when something was observed
that says it is over. This module holds that one write path and the rules
for when each hook may use it.

Three things are kept apart in every row:

- what the agent **reported** about its own work (`reported_outcome`, and the
  report itself, saved as the Run's output);
- what the **runtime** established (`runtime_outcome`): a result was
  delivered, the runtime reported an error, or the Run is no longer running
  and nothing says how it ended;
- what an independent check **verified** (`verified_state`, from the gate).

`outcome` is the headline and never says more than the evidence: `ok` needs a
delivered result whose report claims success. A Run whose end nobody saw is
`unknown`. `interrupted` is kept for a Run whose session was seen to end
while it was still running.

When each hook writes:

- PostToolUse of the dispatch, any result but a background launch: now.
- SubagentStop: never. A stop is an attempt that another hook may block, so
  it is stored on the pending record and overwritten by a later one.
- Stop (end of a turn): background Runs the runtime no longer lists. That is
  what confirms a stop was the end. With no list from the runtime, nothing
  confirms it, and the Run waits.
- SessionEnd: everything the session still has pending.
- SessionStart: nothing of another session's, short of the horizon. Another
  session starting says nothing about whether this one's agents still run.

A stop that was seen and never confirmed still supplies the report, but not
an exact end time: the Run is closed with "ended by", an upper bound.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from metaensemble.lib import session_index
from metaensemble.lib.file_events import clear_agent_file_events, read_agent_file_events
from metaensemble.lib.ledger import (
    OUTCOME_BUDGET_EXCEEDED,
    OUTCOME_FAILED,
    OUTCOME_INTERRUPTED,
    OUTCOME_RECORDING_FAILED,
    OUTCOME_UNKNOWN,
    RUNTIME_COMPLETED,
    RUNTIME_ENDED_UNOBSERVED,
    RUNTIME_FAILED,
    VERIFIED_NOT_RUN,
    Executor,
    Ledger,
    Run,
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

# Which observation closed a Run (`runs.end_evidence`).
END_TOOL_RESULT = "tool_result"          # the dispatch's own result arrived
END_TOOL_FAILURE = "tool_failure"        # the runtime reported the dispatch failed
END_SUBAGENT_STOP = "subagent_stop"      # a stop was observed and the runtime no longer lists the agent
END_NOT_LISTED = "not_listed"            # the runtime no longer lists the agent; no stop was seen
END_TURN_ENDED = "turn_ended"            # the turn ended and the foreground result never arrived
END_SESSION_END = "session_end"          # the session was seen to end
END_HORIZON = "horizon"                  # nothing was observed within the horizon
END_OPERATOR = "operator"                # closed by `metaensemble reconcile`

REASON_SESSION_END = "the session ended while the Run was still running"
REASON_BUDGET_EXCEEDED = "budget exceeded before the result arrived"
REASON_NOT_LISTED = "the runtime no longer lists the Run and no stop was observed"
REASON_TURN_ENDED = "the turn ended and the dispatch returned no result"
REASON_HORIZON = "no evidence of how the Run ended"
REASON_OPERATOR = "closed by `metaensemble reconcile`; the end was not observed"
REASON_CARRIED_ON = "the Run carried on after its last observed stop, and its end was not seen"
REASON_SESSION_END_AFTER_STOP = (
    "the session ended while the Run was still running; its last stop attempt did not end it"
)

# Where a Run's report came from (`deliverable_ref.source`).
SOURCE_HANDBACK = "handback"            # delivered through the hand-back tool
SOURCE_RESULT = "result"                # the dispatch result's own content
SOURCE_LAST_MESSAGE = "last_message"    # the agent's last message at its stop
SOURCE_ERROR = "runtime_error"          # the runtime's error for a failed dispatch

# How long after a stop the runtime must still list the agent as running
# before that is taken to mean the stop did not end the Run. The runtime drops
# a finished agent from its list at once; the margin covers a turn that ends
# in the same instant.
STOP_CONFIRM_GRACE = timedelta(seconds=5)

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
    ended_ts: str
    end_exact: bool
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
    run_gate: bool = True                     # False when there is no time to run it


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


_NO_CHECK_REASON = {
    END_SESSION_END: "the session ended before the check could run",
}


_INPUT_SIDE = ("tokens_in", "cache_read", "cache_create")


def whole_run_tokens(harvest: TranscriptHarvest, last_request: dict[str, int] | None) -> tuple[dict[str, int], str]:
    """A Run's token totals from the agent's own transcript, and what to call them.

    The transcript is counted once per message. The dispatch result's `usage`
    describes one request, the final one, and only completes what the
    transcript holds. A request is known by what went into it: its input and
    cache counts.

    - The transcript's last message is that request. Nothing is added, except
      output tokens its record there is short of: a record written while the
      reply was still arriving can hold a smaller count than the final one.
    - The result's figures are the transcript's own totals. Then it is that
      same total, on a runtime that reports one, and nothing is added.
    - Otherwise the transcript had not caught up with the final request when
      the result arrived, and that request is added, once.
    """
    used = {"tokens_in": harvest.input_tokens, "tokens_out": harvest.output_tokens,
            "cache_read": harvest.cache_read_tokens, "cache_create": harvest.cache_create_tokens}
    if last_request is None:
        return used, "transcript"
    last = harvest.last_usage or {}
    recorded_last = {
        "tokens_in": int(last.get("input_tokens") or 0),
        "tokens_out": int(last.get("output_tokens") or 0),
        "cache_read": int(last.get("cache_read_input_tokens") or 0),
        "cache_create": int(last.get("cache_creation_input_tokens") or 0),
    }
    for known in (recorded_last, dict(used)):
        if all(known[key] == last_request[key] for key in _INPUT_SIDE):
            used["tokens_out"] += max(0, last_request["tokens_out"] - known["tokens_out"])
            return used, "transcript"
    return {key: used[key] + last_request[key] for key in used}, "transcript_plus_last_request"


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
        # message (`whole_run_tokens`). With no transcript the final request
        # is all there is, and the row says so.
        last_request = _usage_tokens(evidence.result)
        if harvest is not None and own and harvest.message_count:
            used, tokens_source = whole_run_tokens(harvest, last_request)
        elif last_request is not None:
            used = last_request
            tokens_source = "result_last_request"
        else:
            used = {"tokens_in": pending.estimated_tokens_in, "tokens_out": estimate_tokens(report),
                    "cache_read": harvest.cache_read_tokens if harvest else 0,
                    "cache_create": harvest.cache_create_tokens if harvest else 0}
            tokens_source = "estimate"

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

        # The gate: a result computed at the stop, else now, else recorded as not run.
        if evidence.gate is not None:
            gate = evidence.gate
        elif evidence.runtime_outcome == RUNTIME_COMPLETED and outcome in ("ok", "partial"):
            gate = (
                compute_gate(pending, state_dir=state_dir, project_root=project_root, touched=touched)
                if evidence.run_gate
                else gate_not_run(_NO_CHECK_REASON.get(
                    evidence.end_evidence, "the Run was closed without the check being run"))
            )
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
            end_exact=1 if evidence.end_exact else 0,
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
    update_pending(state_dir, pending.run_id, **updates)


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
                session_id: str = "") -> str | None:
    """Store a stop attempt on a background Run's pending record.

    Nothing is written to the Ledger: another hook may block the stop, and the
    subagent then carries on. A later stop overwrites this one. The gate runs
    here, in the subagent's own time, so the result is ready when the Run is
    written. Returns the gate's summary to surface, if any.

    A stop for an agent no pending Run is tied to yet is held until the Run
    is known (see `bind_agent`).
    """
    dirs = list(dirs)
    observed = {"ts": _now(), "last_message": last_message or "", "agent_transcript": agent_transcript,
                "stop_hook_active": bool(stop_hook_active)}
    found = find_by_agent(dirs, agent_id)
    if found is None:
        if agent_id and session_id:
            _hold_unmatched(dirs, session_id, str(agent_id), stop=observed)
        return None
    state_dir, pending = found
    project_root = project_root_of(state_dir, pending)
    extra = pending.extra or {}

    probe = Evidence(runtime_outcome=RUNTIME_COMPLETED, end_evidence=END_SUBAGENT_STOP,
                     ended_ts=observed["ts"], end_exact=True, agent_id=agent_id,
                     agent_transcript=agent_transcript)
    harvest, own = _harvest(pending, probe)
    report, _source = select_report(extra, None, harvest, last_message, SOURCE_LAST_MESSAGE)
    reported = classify_outcome(report) if report else None
    if reported in ("ok", "partial"):
        touched = files_touched(state_dir, pending, agent_id, harvest, own, project_root)
        gate = compute_gate(pending, state_dir=state_dir, project_root=project_root, touched=touched)
    else:
        gate = gate_not_run(f"the Run did not finish with a reported success (outcome: {reported or 'unknown'})")

    update_pending(state_dir, pending.run_id, stop=observed, gate=gate)
    return gate.get("summary")


def _stop_of(pending: PendingRun) -> dict[str, Any] | None:
    stop = (pending.extra or {}).get("stop")
    return stop if isinstance(stop, dict) and stop.get("ts") else None


def _carried_on(stop: dict[str, Any]) -> bool:
    """True when the runtime listed the agent as running well after this stop."""
    return bool(stop.get("seen_running_after"))


def _note_still_running(state_dir: Path, pending: PendingRun, stop: dict[str, Any],
                        now: datetime | None = None) -> None:
    """The runtime lists the agent as running. If that is well after its last
    observed stop, the stop did not end the Run, and the record says so."""
    if _carried_on(stop):
        return
    seen = _parse_ts(stop.get("ts"))
    moment = now or datetime.now(timezone.utc)
    if seen is None or moment - seen < STOP_CONFIRM_GRACE:
        return
    update_pending(state_dir, pending.run_id, stop={**stop, "seen_running_after": moment.isoformat()})


def _evidence_from_stop(pending: PendingRun, *, session_id: str, run_gate: bool = True) -> Evidence | None:
    """Evidence for a background Run whose stop the runtime has confirmed: it
    was seen to stop, and the runtime no longer lists it."""
    stop = _stop_of(pending)
    if stop is None:
        return None
    extra = pending.extra or {}
    return Evidence(
        runtime_outcome=RUNTIME_COMPLETED,
        end_evidence=END_SUBAGENT_STOP,
        ended_ts=str(stop["ts"]),
        end_exact=True,
        report_text=stop.get("last_message") or None,
        report_source=SOURCE_LAST_MESSAGE,
        agent_id=extra.get("agent_id"),
        agent_transcript=stop.get("agent_transcript"),
        session_id=session_id,
        gate=extra.get("gate") if isinstance(extra.get("gate"), dict) else None,
        run_gate=run_gate,
    )


def _evidence_after_unconfirmed_stop(state_dir: Path, pending: PendingRun, *, session_id: str,
                                     end_evidence: str, carried_on_outcome: str,
                                     carried_on_reason: str) -> Evidence | None:
    """Evidence for a Run that was seen to stop, where nothing confirmed that
    the stop was its end. None when no stop was seen at all.

    The stop supplies the report, and with it the reported outcome. It does
    not supply an end time: the Run is closed with "ended by", an upper bound.
    If the runtime listed the agent as running after that stop, the stop did
    not end the Run. What it said then is kept as the Run's output, and the
    outcome is the caller's: the Run was still going when it was last seen.
    """
    stop = _stop_of(pending)
    if stop is None:
        return None
    extra = pending.extra or {}
    last = stop.get("last_message") or None
    if _carried_on(stop):
        return _unobserved(state_dir, pending, session_id=session_id, end_evidence=end_evidence,
                           outcome=carried_on_outcome, reason=carried_on_reason,
                           report_text=last, agent_transcript=stop.get("agent_transcript"))
    return Evidence(
        runtime_outcome=RUNTIME_COMPLETED,
        end_evidence=end_evidence,
        ended_ts=_now(),
        end_exact=False,
        report_text=last,
        report_source=SOURCE_LAST_MESSAGE,
        agent_id=extra.get("agent_id"),
        agent_transcript=stop.get("agent_transcript"),
        session_id=session_id,
        gate=extra.get("gate") if isinstance(extra.get("gate"), dict) else None,
        run_gate=False,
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
                outcome: str, reason: str, report_text: str | None = None,
                agent_transcript: str | None = None) -> Evidence:
    """Evidence for a Run that is over although nobody saw how it ended.

    `report_text` is what the agent said at a stop that did not end the Run,
    when there was one. It is kept as the Run's output and does not change the
    outcome.
    """
    cause = _budget_or_recording_cause(state_dir, pending)
    if cause is not None:
        outcome, reason = cause
    return Evidence(
        runtime_outcome=RUNTIME_ENDED_UNOBSERVED,
        end_evidence=end_evidence,
        ended_ts=_now(),
        end_exact=False,
        report_text=report_text,
        report_source=SOURCE_LAST_MESSAGE if report_text else None,
        agent_id=(pending.extra or {}).get("agent_id"),
        agent_transcript=agent_transcript,
        session_id=session_id,
        outcome_override=outcome,
        failure_reason=reason,
        run_gate=False,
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


def settle_turn(dirs: Iterable[Path], session_id: str, background_tasks: Any) -> list[Written]:
    """The end of a turn (Stop).

    `background_tasks` is the runtime's own list of what is still in flight.
    A background Run it lists is left alone. One it no longer lists is over,
    and that is what confirms its last observed stop was the end. When the
    list is absent the runtime could not be asked. A stop alone does not show
    that a Run ended, so background Runs then wait for the session to end.
    A dispatch the session waited on that is still pending here never
    returned a result.
    """
    listed: set[str] | None = None
    if isinstance(background_tasks, list):
        listed = {str(t.get("id")) for t in background_tasks if isinstance(t, dict) and t.get("id")}
    written: list[Written] = []
    for state_dir, pending in session_pendings(dirs, session_id):
        extra = pending.extra or {}
        project_root = project_root_of(state_dir, pending)
        if extra.get("background"):
            if listed is None:
                continue
            stop = _stop_of(pending)
            if extra.get("agent_id") in listed:
                if stop is not None:
                    _note_still_running(state_dir, pending, stop)
                continue
            if stop is None:
                evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_NOT_LISTED,
                                       outcome=OUTCOME_UNKNOWN, reason=REASON_NOT_LISTED)
            elif _carried_on(stop):
                evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_NOT_LISTED,
                                       outcome=OUTCOME_UNKNOWN, reason=REASON_CARRIED_ON,
                                       report_text=stop.get("last_message") or None,
                                       agent_transcript=stop.get("agent_transcript"))
            else:
                evidence = _evidence_from_stop(pending, session_id=session_id)
        else:
            evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_TURN_ENDED,
                                   outcome=OUTCOME_UNKNOWN, reason=REASON_TURN_ENDED)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root, evidence=evidence)
        if result is not None:
            written.append(result)
    return written


def settle_session_end(dirs: Iterable[Path], session_id: str) -> list[Written]:
    """The session was seen to end. Everything it still has pending is over.

    A Run that was seen to stop is written from that stop, with the session's
    end as "ended by": nothing confirmed the stop was the end, so its time is
    not recorded as exact. A Run that was running after its last stop, or
    that never stopped, was still running when the session ended, and is
    recorded as interrupted. No gate runs here: the runtime gives this hook
    very little time.
    """
    dirs = list(dirs)
    written: list[Written] = []
    for state_dir, pending in session_pendings(dirs, session_id):
        evidence = _evidence_after_unconfirmed_stop(
            state_dir, pending, session_id=session_id, end_evidence=END_SESSION_END,
            carried_on_outcome=OUTCOME_INTERRUPTED, carried_on_reason=REASON_SESSION_END_AFTER_STOP,
        )
        if evidence is None:
            evidence = _unobserved(state_dir, pending, session_id=session_id, end_evidence=END_SESSION_END,
                                   outcome=OUTCOME_INTERRUPTED, reason=REASON_SESSION_END)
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
    """How long a pending Run may stay unresolved before it is recorded as unknown.

    `lifecycle.unresolved_horizon_days` in the project's or the user's
    `budgets.yaml`; seven days when unset.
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
    Past the horizon a Run is closed with what is known: from its last stop
    when there was one, otherwise as `unknown`, and never with an invented
    end time. Returns `(written, still_unresolved)`.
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
        evidence = _evidence_after_unconfirmed_stop(
            state_dir, pending, session_id=pending.session_id, end_evidence=END_HORIZON,
            carried_on_outcome=OUTCOME_UNKNOWN, carried_on_reason=REASON_CARRIED_ON,
        )
        if evidence is None:
            evidence = _unobserved(state_dir, pending, session_id=pending.session_id, end_evidence=END_HORIZON,
                                   outcome=OUTCOME_UNKNOWN, reason=REASON_HORIZON)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root, evidence=evidence)
        if result is not None:
            written.append(result)
    return written, unresolved


def settle_by_operator(state_dir: Path, *, older_than: timedelta = timedelta(0),
                       now: datetime | None = None, dry_run: bool = False) -> list[Written]:
    """`metaensemble reconcile`: a person decides the pending Runs are over.

    A Run that was seen to stop is written from that stop, with "ended by"
    now. The rest are recorded as `unknown`: the operator knows they are
    over, not how they ended.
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
        evidence = _evidence_after_unconfirmed_stop(
            state_dir, pending, session_id=pending.session_id, end_evidence=END_OPERATOR,
            carried_on_outcome=OUTCOME_UNKNOWN, carried_on_reason=REASON_CARRIED_ON,
        ) or _unobserved(
            state_dir, pending, session_id=pending.session_id, end_evidence=END_OPERATOR,
            outcome=OUTCOME_UNKNOWN, reason=REASON_OPERATOR)
        result = _write_or_quarantine(pending, state_dir=state_dir, project_root=project_root_of(state_dir, pending),
                           evidence=evidence)
        if result is not None:
            written.append(result)
    return written
