#!/usr/bin/env python3
"""SubagentStop hook.

A SubagentStop is a stop *attempt*: another hook may block it, and the
subagent then carries on and stops again later. So this hook writes nothing
to the Ledger. It stores what it saw on the pending Run of a background
dispatch: when, the last message, the subagent's transcript, and the gate's
result on what the subagent produced. A later stop overwrites it.

The Run is written once, at the end of a turn or of the session, when the
runtime no longer lists the subagent as running (see `lib/lifecycle.py`).

A dispatch the session waited on needs nothing here: its own result arrives
right after this event and carries everything.

A stop can be handled before the launch that ties its agent to a Run has been
recorded. It is then held, and attached when the launch is.

Hook contract: stdin = runtime payload; stdout = `{"continue": true}`; exit 0.
It never blocks.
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
    read_input,
)
from metaensemble.lib.lifecycle import candidate_state_dirs, record_stop  # noqa: E402


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    agent_id = payload.get("agent_id")
    if not agent_id:
        emit({"continue": True})
        return 0

    ctx = activate(payload)
    session_id = payload.get("session_id") or ""
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)
    if not dirs:
        emit({"continue": True})
        return 0

    try:
        record_stop(
            dirs,
            agent_id=str(agent_id),
            last_message=payload.get("last_assistant_message"),
            agent_transcript=payload.get("agent_transcript_path"),
            stop_hook_active=bool(payload.get("stop_hook_active")),
            session_id=session_id,
            background_tasks=payload.get("background_tasks"),
        )
    except Exception as exc:
        log_error("subagent-stop-failed", str(exc), {"agent_id": agent_id})

    emit({"continue": True})
    return 0


if __name__ == "__main__":
    sys.exit(run())
