#!/usr/bin/env python3
"""SubagentStart hook — hands a standing Executor its history.

An Executor keeps its identity across sessions. When a dispatch reuses one,
this hook adds a short history to the subagent's context before its first
prompt: its recent Runs, how each ended and how far it was verified, and
where each report is. The runtime provides this channel for exactly this
purpose (`additionalContext` on SubagentStart).

The dispatch is matched to its Executor by session and Role. If the session
has dispatches waiting for more than one Executor of that Role, nothing is
added: a history handed to the wrong colleague is worse than none.

A fresh Executor has no history and gets none. Outside an adopted project
the hook does nothing.

Hook contract: stdin = runtime payload; stdout = JSON; exit 0. Never blocks.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    activate,
    deactivate,
    emit,
    log_error,
    migration_sql,
    read_input,
)
from metaensemble.lib.continuity import dispatch_history_block, executor_history  # noqa: E402
from metaensemble.lib.ledger import Ledger  # noqa: E402
from metaensemble.lib.lifecycle import candidate_state_dirs, project_root_of, session_pendings  # noqa: E402


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    session_id = payload.get("session_id") or ""
    role = payload.get("agent_type")
    if not session_id or not role:
        emit({"continue": True})
        return 0

    ctx = activate(payload)
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)
    waiting = [
        (state_dir, pending)
        for state_dir, pending in session_pendings(dirs, session_id)
        if pending.role_id == role
    ]
    if len({pending.executor_id for _state_dir, pending in waiting}) != 1:
        emit({"continue": True})
        return 0
    state_dir, pending = waiting[0]

    block = None
    try:
        ledger = Ledger(db_path=state_dir / "department.db")
        try:
            ledger.initialize(migration_sql())
            executor = ledger.get_executor(pending.executor_id)
            if executor is not None:
                block = dispatch_history_block(
                    executor,
                    executor_history(ledger, executor.executor_id),
                    project_root_of(state_dir, pending),
                    total_runs=ledger.count_runs_by_executor(executor.executor_id),
                )
        finally:
            ledger.close()
    except Exception as exc:
        log_error("subagent-start-failed", str(exc), {"agent_id": payload.get("agent_id")})

    if block:
        emit({
            "continue": True,
            "hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": block},
        })
    else:
        emit({"continue": True})
    return 0


if __name__ == "__main__":
    sys.exit(run())
