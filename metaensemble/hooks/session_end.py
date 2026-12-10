#!/usr/bin/env python3
"""SessionEnd hook.

When the session is seen to end, every dispatch it still has pending is over:
subagents work within a single session. That is all the session's end shows.
A Run that was never seen to stop is recorded as `interrupted`. A Run that had
been seen to stop keeps the report of that stop and is recorded as `unknown`:
nothing confirmed that the stop was its end, and the session ending does not.
Either way the time written is "ended by": the Run ended then or earlier.

A session that is only cleared or switched (`clear`, `resume`) is not taken as
evidence that its subagents ended, so nothing is written.

The runtime gives this hook very little time, so no check runs here and the
hook does no more than write what is already known.

Hook contract: stdin = runtime payload; stdout = `{"continue": true}`; exit 0.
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
from metaensemble.lib.lifecycle import candidate_state_dirs, settle_session_end  # noqa: E402

# Reasons that do not show the session's subagents ended.
_NOT_AN_END = frozenset({"clear", "resume"})


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    session_id = payload.get("session_id") or ""
    if not session_id or payload.get("reason") in _NOT_AN_END:
        emit({"continue": True})
        return 0

    ctx = activate(payload)
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)
    if dirs:
        try:
            settle_session_end(dirs, session_id)
        except Exception as exc:
            log_error("session-end-failed", str(exc), {"session_id": session_id})

    emit({"continue": True})
    return 0


if __name__ == "__main__":
    sys.exit(run())
