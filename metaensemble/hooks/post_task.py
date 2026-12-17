#!/usr/bin/env python3
"""PostToolUse hook for dispatches.

Handles three things the runtime reports after a dispatch:

- **The dispatch's own result** (`Task` or `Agent`). A background launch
  (`status: async_launched`) only tells us the runtime's id for the subagent;
  it is bound to the pending Run and nothing is written yet. Any other result
  is the delivered outcome of a dispatch the session waited on, and the Run is
  written now.
- **A failed dispatch** (`PostToolUseFailure`). The Run is written as failed,
  with the runtime's error as the evidence.
- **A handed-back report** (`SubagentHandback`). The report is stored on the
  pending Run of the subagent that made the call.

The result finds its Run by `tool_use_id`. It is never matched to "the newest
pending Run of the session": two dispatches in flight would swap results. A
result whose id matches no pending Run is not given to another one: either
its Run is already recorded, and this is a second delivery, or it is logged.

Hook contract:
- Stdin: agent runtime payload
- Stdout: JSON with `continue: true` (plus the gate's summary, when it has one)
- Exit: 0 always
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    activate,
    deactivate,
    emit,
    log_error,
    read_input,
)
from metaensemble.lib.decisions import quality_surface  # noqa: E402
from metaensemble.lib.ledger import RUNTIME_COMPLETED, RUNTIME_FAILED  # noqa: E402
from metaensemble.lib.lifecycle import (  # noqa: E402
    END_TOOL_FAILURE,
    END_TOOL_RESULT,
    SOURCE_ERROR,
    SOURCE_RESULT,
    Evidence,
    bind_agent,
    candidate_state_dirs,
    find_by_tool_use,
    mark_background,
    project_root_of,
    record_report,
    session_pendings,
    write_run,
)
from metaensemble.lib.quality_gate import QUALITY_OPTIONS  # noqa: E402
from metaensemble.lib.recording import coerce_to_text  # noqa: E402
from metaensemble.lib.transcript import prompt_fingerprint, transcript_path_for_session  # noqa: E402

DISPATCH_TOOLS = ("Task", "Agent")
HANDBACK_TOOL = "SubagentHandback"


def _find_pending(dirs, payload: dict, session_id: str):
    """The pending Run this result belongs to, or None when it cannot be told.

    A result that carries a `tool_use_id` belongs to the pending Run with that
    id and to no other. If none has it, the answer is None: the result is a
    second delivery of one already recorded, or it is not ours. It is never
    handed to another dispatch that happens to be waiting.

    Only a runtime that sends no id at all is matched another way, and only
    when the match is the only one possible: the single waiting dispatch with
    the same prompt and Role, or, when the result carries no prompt to compare,
    the single dispatch waiting. A result that names an agent whose Run is
    already recorded is a second delivery and is matched to nothing. A result
    with neither id cannot be recognized as a second delivery, which is why
    this path is kept this narrow.
    """
    tool_use_id = payload.get("tool_use_id")
    if tool_use_id:
        return find_by_tool_use(dirs, tool_use_id)
    if _already_recorded(dirs, payload):
        return None
    waiting = [
        (state_dir, pending)
        for state_dir, pending in session_pendings(dirs, session_id)
        if not (pending.extra or {}).get("background")
    ]
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    fingerprint = prompt_fingerprint(tool_input.get("prompt"))
    role = tool_input.get("subagent_type")
    if fingerprint:
        same = [
            (state_dir, pending) for state_dir, pending in waiting
            if (pending.extra or {}).get("tool_prompt_sha256") == fingerprint
            and (not role or pending.role_id == role)
        ]
        return same[0] if len(same) == 1 else None
    return waiting[0] if len(waiting) == 1 else None


def _already_recorded(dirs, payload: dict) -> bool:
    """True when the Run this result belongs to is already in the Ledger.

    Recognized by the dispatch call's own id, which every recorded Run keeps,
    and so whatever shape the result has: a completed result, a failure, or an
    older runtime's result that names no agent. The agent id is a second way.
    """
    tool_use_id = payload.get("tool_use_id")
    response = payload.get("tool_response")
    if response is None:
        response = payload.get("tool_output")
    agent_id = response.get("agentId") if isinstance(response, dict) else None
    if not tool_use_id and not agent_id:
        return False
    from metaensemble.lib.ledger import Ledger, canonical_migration_sql

    for state_dir in dirs:
        db = Path(state_dir) / "department.db"
        if not db.is_file():
            continue
        try:
            ledger = Ledger(db_path=db)
            try:
                ledger.initialize(canonical_migration_sql())
                if tool_use_id and ledger.run_exists_for_tool_use(str(tool_use_id)):
                    return True
                if agent_id and ledger.run_exists_for_agent(str(agent_id)):
                    return True
            finally:
                ledger.close()
        except Exception:  # nosec B112 - an unreadable Ledger is not proof of anything
            continue
    return False


def _handback(payload: dict) -> int:
    """Store a report a subagent delivered through the hand-back tool."""
    ctx = activate(payload)
    session_id = payload.get("session_id") or ""
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    try:
        record_report(dirs, payload.get("agent_id"), tool_input.get("message"), session_id=session_id)
    except Exception as exc:
        log_error("handback-record-failed", str(exc), {"agent_id": payload.get("agent_id")})
    emit({"continue": True})
    return 0


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    tool_name = payload.get("tool_name")
    if tool_name == HANDBACK_TOOL:
        return _handback(payload)
    if tool_name not in DISPATCH_TOOLS:
        emit({"continue": True})
        return 0

    ctx = activate(payload)
    session_id = payload.get("session_id") or "unknown-session"
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)
    if not dirs:
        # Not an adopted project and no dispatch of ours in flight.
        emit({"continue": True})
        return 0

    found = _find_pending(dirs, payload, session_id)
    if found is None:
        # A result that is delivered a second time finds its Run already
        # written. That is not an error and is not logged as one.
        if not _already_recorded(dirs, payload):
            log_error(
                "post-task-no-pending",
                "no pending Run could be matched to this result; nothing was guessed",
                {"session_id": session_id, "tool_use_id": payload.get("tool_use_id")},
            )
        emit({"continue": True})
        return 0
    state_dir, pending = found

    response = payload.get("tool_response")
    if response is None:
        response = payload.get("tool_output")
    result = response if isinstance(response, dict) else None
    agent_id = result.get("agentId") if result else None
    failed_event = payload.get("hook_event_name") == "PostToolUseFailure"

    # A background launch: the subagent has only just started.
    if not failed_event and result and (result.get("status") == "async_launched" or result.get("isAsync") is True):
        if agent_id:
            try:
                bind_agent(state_dir, pending, str(agent_id))
            except Exception as exc:
                log_error("post-task-bind-failed", str(exc), {"run_id": pending.run_id, "agent_id": agent_id})
        else:
            # The Run is in the background and nothing says as which agent. It
            # is not a dispatch the session waits on, so the turn ending must
            # not be read as its end.
            try:
                mark_background(state_dir, pending)
            except Exception as exc:
                log_error("post-task-bind-failed", str(exc), {"run_id": pending.run_id})
            log_error("post-task-launch-without-agent-id", "background launch carried no agentId",
                      {"run_id": pending.run_id})
        emit({"continue": True})
        return 0

    now = datetime.now(timezone.utc).isoformat()
    # Some runtimes omit `transcript_path`; it can be derived from the session.
    parent_transcript = payload.get("transcript_path")
    if not parent_transcript:
        derived = transcript_path_for_session(session_id)
        parent_transcript = str(derived) if derived else None
    if failed_event:
        evidence = Evidence(
            runtime_outcome=RUNTIME_FAILED,
            end_evidence=END_TOOL_FAILURE,
            ended_ts=now,
            report_text=str(payload.get("error") or ""),
            report_source=SOURCE_ERROR,
            agent_id=agent_id,
            parent_transcript=parent_transcript,
            session_id=session_id,
            failure_reason="interrupted" if payload.get("is_interrupt") else None,
        )
    else:
        runtime_failed = response is None or bool(result and result.get("is_error"))
        evidence = Evidence(
            runtime_outcome=RUNTIME_FAILED if runtime_failed else RUNTIME_COMPLETED,
            end_evidence=END_TOOL_RESULT,
            ended_ts=now,
            report_text=coerce_to_text(response),
            report_source=SOURCE_RESULT,
            result=result,
            agent_id=agent_id,
            parent_transcript=parent_transcript,
            session_id=session_id,
        )

    try:
        written = write_run(
            pending, state_dir=state_dir, project_root=project_root_of(state_dir, pending), evidence=evidence,
        )
    except Exception as exc:
        log_error("post-task-failed", str(exc), {"run_id": pending.run_id})
        emit({"continue": True})
        return 0

    if written is not None and written.gate_summary:
        # A summary is there only when the gate flagged the Deliverable. The
        # Principal is shown the finding, the four options and how a choice
        # is recorded (`systemMessage`). The Coordinator reads the same text
        # (`additionalContext`), so it can act on the Principal's answer.
        surface = quality_surface(written.run_id, written.gate_summary, QUALITY_OPTIONS)
        emit({
            "continue": True,
            "systemMessage": surface,
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": (
                    "The quality gate flagged this Run's Deliverable. "
                    "The Principal was shown this:\n" + surface
                ),
            },
        })
    else:
        emit({"continue": True})
    return 0


if __name__ == "__main__":
    sys.exit(run())
