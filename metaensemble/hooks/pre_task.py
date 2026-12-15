#!/usr/bin/env python3
"""PreToolUse hook for Task invocations.

The PreToolUse hook is the gatekeeper for every Task tool invocation. Its
responsibilities (per ARCHITECTURE.md §8):

1. Derive identity. From the agent-runtime payload (`tool_input`,
   `session_id`, `cwd`), determine which Role is being dispatched, which
   Executor owns the work, and which Task it belongs to.
2. Materialize the rows that downstream queries depend on (`roles`,
   `executors`, `tasks`), all idempotent.
3. Validate the Manifest if one is referenced via the `[manifest: hm-...]`
   prompt marker. A dispatch whose Manifest is missing or invalid is
   refused: the gate judges a dispatch by its Manifest.
4. Estimate token cost from the prompt text and run the cost gate.
5. Stamp a pending-Run sidecar on disk so PostToolUse can complete the
   record.
6. Either allow the Task or block it through the runtime's native
   permission surface (the runtime ignores stdout JSON on non-zero
   exits, so blocking is a JSON decision, not an exit code).

Hook contract:
- Stdin: agent runtime payload
- Stdout: JSON. Allow: `continue: true` (NOTIFY adds `systemMessage` for
  the Principal and the same text as `additionalContext` for the
  Coordinator; a dispatch let through on the Principal's recorded approval
  adds a `systemMessage` saying so).
  Block: the native PreToolUse permission decision
  (`hookSpecificOutput.permissionDecision: "deny"` with
  `permissionDecisionReason`) plus the legacy `decision: "block"` /
  `reason` pair for older runtimes.
- Exit: 0 on every decided path; non-zero only on unexpected crash
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    activate,
    current_window_id,
    db_path_for_state,
    deactivate,
    emit,
    log_error,
    migration_sql,
    read_input,
)
from metaensemble.lib import session_index  # noqa: E402
from metaensemble.lib.config import effective_capacity_tokens, load_budget_config  # noqa: E402
from metaensemble.lib.cost_gate import (  # noqa: E402
    CostGateDecision,
    GateState,
    dispatch_irreversibility,
    evaluate,
)
from metaensemble.lib.decisions import (  # noqa: E402
    Approval,
    Fingerprint,
    approvals_that_do_not_cover,
    claim_approval,
    file_sha256,
    params_fingerprint,
    record_command,
)
from metaensemble.lib.ids import uuid7  # noqa: E402
from metaensemble.lib.ledger import GATE_COST, Ledger  # noqa: E402
from metaensemble.lib.manifest import load_manifest  # noqa: E402
from metaensemble.lib.recording import (  # noqa: E402
    ensure_executor,
    ensure_role,
    ensure_task,
    estimate_tokens,
    manifest_path_for,
    parse_markers,
)
from metaensemble.lib.sidecar import PendingRun, write_pending  # noqa: E402
from metaensemble.lib.transcript import prompt_fingerprint  # noqa: E402


def _explain_manifest_failure(exc: Exception, manifest_id: str, path: Path) -> str:
    """Render a Coordinator-actionable error message from a validation failure.

    YAML parser/scanner errors carry a `problem_mark` with a line and column.
    JSON-Schema validation errors carry a `path` and a `message`. We surface
    whichever the underlying exception provides so the Coordinator can fix
    the specific offending line rather than guessing at the source of failure.
    """
    base = f"Manifest `{manifest_id}` failed validation at `{path}`."

    # YAML parser/scanner errors.
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None)
    if mark is not None and problem:
        line = getattr(mark, "line", None)
        column = getattr(mark, "column", None)
        loc = (
            f" at line {line + 1}, column {column + 1}"
            if line is not None and column is not None
            else ""
        )
        return (
            f"{base}\n"
            f"  YAML parser: {problem}{loc}.\n"
            "  Common cause: a string containing `:`, `→`, `#`, or a quote was "
            "left unquoted. Wrap the value in double quotes and retry."
        )

    # jsonschema.ValidationError carries `.message` and `.absolute_path`.
    message = getattr(exc, "message", None)
    abs_path = getattr(exc, "absolute_path", None)
    if message is not None:
        field_loc = ""
        if abs_path is not None:
            try:
                parts = list(abs_path)
                if parts:
                    field_loc = f" at field `{'.'.join(str(p) for p in parts)}`"
            except TypeError:
                pass
        return (
            f"{base}\n"
            f"  Schema: {message}{field_loc}.\n"
            "  See the Manifest authoring rules in metaensemble-protocol/SKILL.md. "
            "Non-contract fields belong under `extras` or in the Deliverable, not "
            "as top-level Manifest properties."
        )

    return f"{base}\n  {type(exc).__name__}: {exc}"


def _remaining_window(
    ledger: Ledger, window_id: str, capacity_tokens: int,
) -> tuple[int, int, dict]:
    """Compute remaining window tokens from BOTH the Ledger AND the runtime.

    Returns (remaining_tokens, used_tokens, breakdown). The breakdown
    surfaces where the burn came from — useful for the standup digest
    and for the doctor's drift check.

    Truth comes from the runtime's session jsonls (cross-session,
    captures the main agent's reads/edits and other sessions in the
    same 5-hour bucket). The Ledger is consulted as a fallback when the
    runtime data is unavailable, and as a comparator the doctor uses to
    detect drift.
    """
    # Local import keeps the hook startup fast when runtime_state isn't
    # needed (e.g., for non-Task tool invocations that short-circuit).
    from metaensemble.lib.runtime_state import get_window_burn as _runtime_burn

    ledger_burn = ledger.get_window_burn(window_id)
    ledger_used = ledger_burn.total_tokens_in + ledger_burn.total_tokens_out

    runtime_burn = _runtime_burn(window_id=window_id)
    runtime_used = runtime_burn.input_tokens + runtime_burn.output_tokens

    # When runtime data exists, it is authoritative. Otherwise fall back
    # to Ledger-only.
    used = max(runtime_used, ledger_used)
    remaining = max(0, capacity_tokens - used)
    breakdown = {
        "ledger_used": ledger_used,
        "runtime_used": runtime_used,
        "runtime_cache_read": runtime_burn.cache_read_tokens,
        "runtime_cache_create": runtime_burn.cache_creation_tokens,
        "runtime_message_count": runtime_burn.message_count,
    }
    return remaining, used, breakdown


# The same four structured options apply on both NOTIFY and BLOCK so the
# Principal never has to invent the right intervention under time pressure.
# What differs between the two states is what happens meanwhile: a NOTIFY
# dispatch starts as its notice is shown, and a BLOCK dispatch does not
# start until the Principal chooses.
_DECISION_OPTIONS: tuple[dict, ...] = (
    {"id": 1, "label": "Approve and proceed at current tier"},
    {"id": 2, "label": "Drop the model tier and retry (haiku/sonnet)"},
    {"id": 3, "label": "Split the Task into smaller Manifests"},
    {"id": 4, "label": "Send the Manifest back for revision"},
)


def _block_payload(stop_reason: str) -> dict:
    """Build the stdout payload for a blocked dispatch.

    The runtime only parses stdout JSON on exit 0, so blocking rides the
    JSON decision contract rather than the exit code: the native
    PreToolUse permission decision under `hookSpecificOutput` for
    runtimes that consume the permission surface (a proper denial
    instead of a generic hook error), plus the legacy top-level
    `decision`/`reason` pair for runtimes that predate it. The reason
    text is identical on both channels. `continue` is deliberately
    absent — `continue: false` halts the whole turn, while a denied
    dispatch must leave the Coordinator free to present the structured
    options to the Principal.
    """
    return {
        "decision": "block",
        "reason": stop_reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": stop_reason,
        },
    }


def _format_decision_surface(
    decision: CostGateDecision, est_tokens: int, *, blocked: bool, run_id: str,
    notes: list[str] | None = None,
) -> str:
    """Render the Principal-facing decision surface for NOTIFY or BLOCK.

    The diagnosis and option set are the same in both states. The
    header marks block vs notify so the Coordinator can route the
    message correctly, and the closing line states the default action
    so the Principal knows what happens if they take no action. The
    last lines give the command that records the Principal's choice in
    the Ledger, with the id of this dispatch's Run.
    """
    header = (
        "## MetaEnsemble cost gate — block"
        if blocked
        else "## MetaEnsemble cost gate — notify"
    )
    default_line = (
        "Default: paused. Choose an option to proceed."
        if blocked
        else "Default: proceed. The dispatch has started; to change course, stop it and choose an option."
    )
    lines = [
        header,
        f"Reason: {decision.reason}",
        f"Estimated tokens: {est_tokens} ({decision.estimated_pct_of_window:.1f}% of window capacity)",
    ]
    # When the gate holds a dispatch because its Manifest pattern is new,
    # the Principal needs to know that letting it run is the ordinary way
    # a pattern becomes familiar, and when the gate will stop asking.
    if decision.hint:
        lines.extend(["", f"Hint: {decision.hint}"])
    # An approval that is on record and does not apply here, and why.
    for note in notes or []:
        lines.extend(["", f"Note: {note}"])
    lines.extend([
        "",
        "Options:",
    ])
    for opt in _DECISION_OPTIONS:
        lines.append(f"  {opt['id']}. {opt['label']}")
    lines.extend(["", default_line])
    command = record_command(run_id, GATE_COST)
    if blocked:
        lines.extend([
            f"The Principal's choice is recorded with: {command}",
            "Once option 1 is recorded, this same dispatch, sent again unchanged, proceeds once.",
        ])
    else:
        lines.append(f"A choice the Principal makes is recorded with: {command}")
    return "\n".join(lines)


def _approved_note(decision: CostGateDecision, approval: Approval) -> str:
    """What the Principal is shown when a held dispatch starts on their approval."""
    return "\n".join([
        "## MetaEnsemble cost gate — proceeding on a recorded approval",
        f"The gate held this dispatch: {decision.reason}",
        f"Decision {approval.decision_id} in the Ledger lets it through, once.",
    ])


def _persist_decision_sentinel(
    session_id: str,
    task_id: str | None,
    manifest_id: str | None,
    decision: CostGateDecision,
    est_tokens: int,
    run_state_dir: Path,
    *,
    blocked: bool,
    run_id: str,
    fingerprint: Fingerprint,
) -> None:
    """Write the structured decision surface to a sentinel file.

    The agent runtime renders a hook's exit-2 return as a generic
    "hook error" without surfacing the hook's stdout to the dispatching
    agent, and even for NOTIFY the Coordinator may want machine-readable
    options to surface to the Principal in a richer form than a single
    `systemMessage` line. Writing to `<state>/blocks/` or
    `<state>/notifies/` gives the Coordinator a stable place to query
    after a gated dispatch.
    """
    import json as _json
    bucket = "blocks" if blocked else "notifies"
    out_dir = run_state_dir / bucket
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "task_id": task_id,
            "manifest_id": manifest_id,
            "state": "block" if blocked else "notify",
            "reason": decision.reason,
            "estimated_tokens": est_tokens,
            "estimated_pct_of_window": decision.estimated_pct_of_window,
            "options": list(_DECISION_OPTIONS),
            "default": "paused" if blocked else "proceed",
            # The id of this dispatch's Run: the Run that started (notify),
            # or the one that starts if the Principal lets it (block).
            "run_id": run_id,
            # The grounds the gate holds it on, as the reason names them. An
            # approval covers these and no ground that arises later.
            "causes": list(decision.causes),
            # What makes a dispatch that is sent again the same dispatch.
            **fingerprint.as_fields(),
        }
        sentinel = out_dir / f"{session_id}-{datetime.now(timezone.utc).strftime('%H%M%S%f')}.json"
        sentinel.write_text(_json.dumps(record, indent=2))
    except Exception:  # nosec B110
        # Never block the gate on the sentinel write.
        pass


def _explain_missing_manifest(manifest_id: str, run_state_dir: Path) -> str:
    """What the Coordinator is told when the Manifest a dispatch names is not on disk."""
    folder = run_state_dir.parent / "manifests"
    return (
        f"Manifest `{manifest_id}`, which this dispatch names, was not found: "
        f"no `{manifest_id}.yaml` is in `{folder}`.\n"
        "  The gate reads a Manifest's budget, its `irreversible` declaration and its task "
        "from that file, so a dispatch whose Manifest it cannot read does not start.\n"
        "  Write the Manifest there, or correct the id in the `[manifest: ...]` marker, "
        "and send the dispatch again."
    )


def _resolve_manifest(
    ledger: Ledger, manifest_id: str | None, session_id: str, run_state_dir: Path
) -> tuple[str | None, dict | None, str, int | None, int | None]:
    """Resolve and validate the Manifest referenced by the dispatch prompt.

    Returns `(manifest_path, manifest_data, task_type, budget_from_manifest,
    early_exit_code)`. `early_exit_code` is non-None when the caller should
    return immediately — the block payload (native permission denial plus
    the legacy decision/reason pair) has already been emitted here.
    """
    if not manifest_id:
        return None, None, "task", None, None

    resolved = manifest_path_for(run_state_dir, manifest_id)
    if resolved is None:
        log_error(
            "manifest-not-found",
            f"prompt referenced manifest_id {manifest_id} but no file matched",
            {"manifest_id": manifest_id, "session_id": session_id},
        )
        # A dispatch that names a Manifest is governed by it: its budget, its
        # `irreversible` declaration and its task are read from the file. When
        # the file is not there the gate cannot judge the dispatch, so the
        # dispatch does not start.
        emit(_block_payload(_explain_missing_manifest(manifest_id, run_state_dir)))
        return None, None, "task", None, 0

    try:
        manifest_data = load_manifest(resolved)
    except Exception as exc:
        log_error(
            "manifest-validation-failed",
            str(exc),
            {"manifest_id": manifest_id, "path": str(resolved)},
        )
        reason = _explain_manifest_failure(exc, manifest_id, resolved)
        emit(_block_payload(reason))
        return None, None, "task", None, 0

    task_type = manifest_data.get("task", "task")
    constraints = manifest_data.get("constraints") or {}
    budget_value = constraints.get("window_budget")
    budget_from_manifest = (
        budget_value if isinstance(budget_value, int) and budget_value > 0 else None
    )
    return str(resolved), manifest_data, task_type, budget_from_manifest, None


def _count_pattern_runs(ledger: Ledger, role_id: str, task_type: str) -> int:
    """Count the successful Runs of this (role_id, task_type) pattern.

    Used by the novelty check. A pattern is novel while the count is below
    the configured drop-to-auto threshold: held below drop-to-notify, flagged
    from there on. Indexed read on
    `idx_runs_executor` (covers role lookup via Executor) and the tasks
    join is bounded by the limit.
    """
    return ledger.count_pattern_runs(role_id, task_type)


def _emit_decision_result(
    decision: CostGateDecision,
    session_id: str,
    task_id: str | None,
    manifest_id: str | None,
    estimated_tokens: int,
    run_state_dir: Path,
    *,
    run_id: str,
    fingerprint: Fingerprint,
    approval: Approval | None = None,
    notes: list[str] | None = None,
) -> int:
    """Emit the hook's stdout payload for the cost-gate decision and return
    the exit code. AUTO proceeds silently; NOTIFY proceeds with options
    surfaced; BLOCK pauses with the same options surfaced, unless the
    Principal's recorded approval lets this dispatch through."""
    if decision.state == GateState.AUTO:
        emit({"continue": True})
        return 0
    if approval is not None:
        emit({"continue": True, "systemMessage": _approved_note(decision, approval)})
        return 0
    blocked = decision.state == GateState.BLOCK
    _persist_decision_sentinel(
        session_id, task_id, manifest_id, decision, estimated_tokens,
        run_state_dir,
        blocked=blocked,
        run_id=run_id,
        fingerprint=fingerprint,
    )
    surface = _format_decision_surface(
        decision, estimated_tokens, blocked=blocked, run_id=run_id, notes=notes,
    )
    if blocked:
        emit(_block_payload(surface))
        return 0
    # `systemMessage` is shown to the person. The Coordinator reads
    # `additionalContext`, so it can act on the Principal's answer.
    emit({
        "continue": True,
        "systemMessage": surface,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": (
                "The cost gate flagged this dispatch and let it start. "
                "The Principal was shown this:\n" + surface
            ),
        },
    })
    return 0


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input", {}) or {}

    # Only gate subagent dispatches. The runtime has been called this tool
    # both `Task` (older) and `Agent` (current); accept either name. Every
    # other tool passes through cleanly.
    if tool_name not in ("Task", "Agent"):
        emit({"continue": True})
        return 0

    session_id = payload.get("session_id") or "unknown-session"

    # Identity derivation.
    subagent_type = tool_input.get("subagent_type") or "general-purpose"
    prompt = tool_input.get("prompt") or ""

    # A dispatch belongs to an adopted project, or MetaEnsemble stays out of
    # it entirely: no gate, no stamp, nothing written.
    ctx = activate(payload)
    if ctx is None:
        emit({"continue": True})
        return 0

    markers = parse_markers(prompt)
    run_state_dir = ctx.state_dir
    project_root = ctx.root
    manifest_id = markers.get("manifest_id")
    continuing_alias = markers.get("continuing_alias")
    explicit_task_id = markers.get("task_id")

    # Protocol guard: multi-instance patterns (`--fanout N`, `--consensus N`)
    # are only meaningful for N >= 2. The Coordinator surfaces the requested
    # N via `[fanout: N]` / `[consensus: N]` markers in each Executor's
    # prompt; we reject the dispatch deterministically before any model work
    # happens. This is the enforceable line — slash-command files are read
    # by a model and cannot themselves prevent execution.
    for marker_name in ("fanout", "consensus"):
        raw = markers.get(marker_name)
        if raw is None:
            continue
        try:
            n = int(raw)
        except ValueError:
            n = -1
        if n < 2:
            stop_reason = (
                f"MetaEnsemble protocol: --{marker_name} requires N >= 2 "
                f"(got {raw}). The dispatch is rejected before any Executor "
                "work happens."
            )
            emit(_block_payload(stop_reason))
            return 0

    try:
        ledger = Ledger(db_path=db_path_for_state(run_state_dir))
        ledger.initialize(migration_sql())

        manifest_path, manifest_data, task_type, budget_from_manifest, early = (
            _resolve_manifest(ledger, manifest_id, session_id, run_state_dir)
        )
        if early is not None:
            return early

        # Role + Executor materialization.
        ensure_role(ledger, subagent_type)
        executor_result = ensure_executor(
            ledger,
            role_id=subagent_type,
            continuing_alias=continuing_alias,
            force_fresh=bool(markers.get("fresh")),
        )
        executor = executor_result.executor

        # Task identity (the row itself is materialized below, only when the
        # cost gate does not BLOCK — a blocked dispatch never ran and should
        # not leave an orphan `in_progress` row in the Ledger).
        task_id = explicit_task_id or f"task-{uuid7().hex[:12]}"

        # Cost gate.
        estimated_tokens_in = (
            budget_from_manifest
            if budget_from_manifest is not None
            else estimate_tokens(prompt)
        )
        config = load_budget_config(project_path=project_root / ".metaensemble" / "budgets.yaml")
        window_id = current_window_id()
        # Auto-calibrated capacity from observed historical peak. The
        # manual `window_capacity_tokens` is the floor; the runtime peak
        # raises the ceiling for users on larger plans.
        capacity = effective_capacity_tokens(config)
        remaining, used, _breakdown = _remaining_window(ledger, window_id, capacity)
        irreversible_because = dispatch_irreversibility(
            tool_name, tool_input, manifest_data, config.irreversible_actions,
        )

        # Novelty applies only when the Coordinator referenced a Manifest. A
        # Manifest signature is what "pattern" means in the cost-gate sense;
        # auto-discovered Tasks without a Manifest skip the novelty check so
        # ordinary Claude Code subagent dispatches don't trip the block.
        pattern_runs = None
        if manifest_data is not None:
            pattern_runs = _count_pattern_runs(ledger, subagent_type, task_type)
            is_novel = (
                config.novelty_block_first_run
                and pattern_runs < config.novelty_drop_to_auto_after
            )
        else:
            is_novel = False

        decision = evaluate(
            estimated_tokens=estimated_tokens_in,
            remaining_window_tokens=remaining,
            is_irreversible=irreversible_because is not None,
            is_novel_pattern=is_novel,
            config=config,
            window_capacity_tokens=capacity,
            used_window_tokens=used,
            irreversible_because=irreversible_because,
            pattern_runs=pattern_runs,
        )

        # A dispatch the gate holds can be let through by the Principal. If
        # this is that same dispatch sent again, it starts under the id the
        # held dispatch was given, so the Decision and the Run share it.
        prompt_sha256 = prompt_fingerprint(prompt)
        fingerprint = Fingerprint(
            session_id=session_id,
            role_id=subagent_type,
            prompt_sha256=prompt_sha256,
            manifest_id=manifest_id,
            manifest_sha256=file_sha256(manifest_path),
            params_sha256=params_fingerprint(tool_input),
        )
        approval = None
        notes: list[str] = []
        if decision.state == GateState.BLOCK:
            try:
                approval = claim_approval(ledger, run_state_dir, fingerprint, decision.causes)
                if approval is None:
                    notes = approvals_that_do_not_cover(
                        ledger, run_state_dir, fingerprint, decision.causes,
                    )
            except Exception as exc:
                # Any doubt means no approval: the dispatch stays held.
                approval = None
                log_error("approval-lookup-failed", str(exc), {"session_id": session_id})
        run_id = approval.run_id if approval is not None else str(uuid7())
        if approval is not None and approval.task_id and not explicit_task_id:
            # The Task the held dispatch was given, so the Decision and the
            # Run it let through name the same one.
            task_id = approval.task_id
        proceeding = decision.state != GateState.BLOCK or approval is not None

        # Sidecar written only when proceeding (auto, notify, or a held
        # dispatch the Principal let through). If the gate holds it,
        # PostToolUse never fires, so there is nothing to complete.
        pending = PendingRun(
            run_id=run_id,
            session_id=session_id,
            executor_id=executor.executor_id,
            task_id=task_id,
            role_id=subagent_type,
            model_tier=(
                (manifest_data or {}).get("constraints", {}).get("model_tier", "sonnet")
                if manifest_data
                else "sonnet"
            ),
            started_ts=datetime.now(timezone.utc).isoformat(),
            window_id=window_id,
            estimated_tokens_in=estimated_tokens_in,
            manifest_id=manifest_id,
            manifest_path=manifest_path,
            extra={
                "transcript_path": payload.get("transcript_path"),
                "tool_prompt_sha256": prompt_sha256,
                # Links this stamp to the dispatch's own result, which is
                # how the result finds its Run.
                "tool_use_id": payload.get("tool_use_id"),
                # The project this Run belongs to. Later events of the same
                # dispatch may arrive from another working directory.
                "project_root": str(project_root.resolve(strict=False)),
            },
        )
        if proceeding:
            # Materialize the task row now that the dispatch is proceeding.
            ensure_task(ledger, task_id, task_type, manifest_path)
            write_pending(run_state_dir, pending)
            try:
                # A lookup hint so later events of this dispatch find the
                # project even from another working directory.
                session_index.add(session_id, run_state_dir)
            except OSError as exc:
                log_error(
                    "session-index-write-failed",
                    str(exc),
                    {"session_id": session_id, "run_id": pending.run_id},
                )

        ledger.close()
    except Exception as exc:
        log_error("pre-task-evaluation-failed", str(exc))
        emit({"continue": True, "systemMessage": "(cost gate unavailable; proceeding)"})
        return 0

    return _emit_decision_result(
        decision, session_id, task_id, manifest_id, estimated_tokens_in, run_state_dir,
        run_id=run_id, fingerprint=fingerprint, approval=approval, notes=notes,
    )


if __name__ == "__main__":
    sys.exit(run())
