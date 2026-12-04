#!/usr/bin/env python3
"""SessionEnd hook.

When the session is seen to end, every dispatch it still has pending is over:
subagents work within a single session. A Run that had been seen to stop keeps
the report of that stop. Nothing confirmed that the stop was its end, so the
session's end is recorded as an upper bound on when it ended. A Run that was
still running is recorded as `interrupted`, with the same upper bound.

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
