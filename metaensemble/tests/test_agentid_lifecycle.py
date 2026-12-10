"""Background dispatch lifecycle, correlated by the runtime's agent id.

Covers what session-keyed correlation cannot handle: fan-out, several
dispatches in flight in one session. A result finds its Run by `tool_use_id`,
a background launch binds the runtime's `agentId` to that Run's pending
record, and everything the subagent does afterwards is matched by that id.
No marker files are involved.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from metaensemble.lib.ledger import Executor, Ledger
from metaensemble.lib.sidecar import (
    PendingRun,
    pending_by_tool_use_id,
    pending_dir,
    read_pending,
    write_pending,
)
from metaensemble.tests.agent_transcripts import ended_transcript

HOOKS = Path(__file__).resolve().parent.parent / "hooks"
MIGRATION = Path(__file__).resolve().parent.parent / "state" / "migrations" / "001_init.sql"

# The command tag the file-event hook looks for, assembled so that this file's
# own text never contains it.
_COMMAND_TAG = "<command-name>" + "/dispatch" + "</command-name>"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _seed_ledger(state_root: Path) -> None:
    state_root.mkdir(parents=True, exist_ok=True)
    L = Ledger(db_path=state_root / "department.db")
    L.initialize(MIGRATION.read_text())
    L._conn.execute(
        "INSERT INTO roles (role_id, version, spec_path, model_tier, created_ts) VALUES (?,?,?,?,?)",
        ("backend", "1.0.0", "roles/backend.md", "sonnet", _now()),
    )
    L._conn.execute(
        "INSERT INTO tasks (task_id, task_type, status, created_ts) VALUES (?,?,?,?)",
        ("task-1", "test", "in_progress", _now()),
    )
    L._conn.commit()
    L.upsert_executor(Executor("exec-1", "be-1", "backend", None, _now(), _now(), "active"))
    L.close()


def _pending(run_id: str, tool_use_id: str, session: str = "sess-A", **extra) -> PendingRun:
    return PendingRun(
        run_id=run_id, session_id=session, executor_id="exec-1", task_id="task-1",
        role_id="backend", model_tier="sonnet", started_ts=_now(),
        window_id="2026-05-19T07", estimated_tokens_in=100,
        extra={"tool_use_id": tool_use_id, **extra},
    )


def _invoke(hook: str, payload: dict, state_root: Path, home: Path):
    env = os.environ.copy()
    env["METAENSEMBLE_STATE_DIR"] = str(state_root)
    env["PYTHONPATH"] = str(HOOKS.parent.parent)
    env["HOME"] = str(home)
    env.pop("CLAUDE_PROJECT_DIR", None)
    p = subprocess.run(
        [sys.executable, str(HOOKS / hook)],
        input=json.dumps(payload), capture_output=True, text=True, env=env,
        cwd=str(state_root.parent),
    )
    return p.returncode, p.stdout, p.stderr


def _runs(state_root: Path):
    L = Ledger(db_path=state_root / "department.db")
    try:
        return L.get_recent_runs(limit=20)
    finally:
        L.close()


def _launch(state_root: Path, home: Path, tool_use_id: str, agent_id: str, session: str = "sess-A"):
    return _invoke("post_task.py", {
        "tool_name": "Agent",
        "tool_response": {"status": "async_launched", "agentId": agent_id, "isAsync": True},
        "tool_use_id": tool_use_id, "session_id": session, "cwd": str(state_root.parent),
    }, state_root, home)


def _stop_agent(state_root: Path, home: Path, agent_id: str, message: str, session: str = "sess-A"):
    # The runtime's list still shows a background agent at its own stop, and the
    # stop names the agent's own transcript, which ends with what it said.
    transcript = ended_transcript(home / "agent-transcripts" / session, agent_id, message)
    return _invoke("subagent_stop.py", {
        "agent_id": agent_id, "session_id": session,
        "last_assistant_message": message, "cwd": str(state_root.parent),
        "agent_transcript_path": str(transcript),
        "background_tasks": [{"id": agent_id, "type": "subagent", "status": "running"}],
    }, state_root, home)


def _end_turn(state_root: Path, home: Path, listed: list[str], session: str = "sess-A"):
    return _invoke("session_summary.py", {
        "hook_event_name": "Stop", "session_id": session, "cwd": str(state_root.parent),
        "background_tasks": [{"id": a, "type": "subagent", "status": "running"} for a in listed],
    }, state_root, home)


# --- lib-level: correlation by tool_use_id distinguishes fan-out -----------

def test_pending_by_tool_use_id_distinguishes_fanout(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    state_root.mkdir(parents=True)
    write_pending(state_root, _pending("r1", "T1"))
    write_pending(state_root, _pending("r2", "T2"))  # same session, newer
    assert pending_by_tool_use_id(state_root, "T1").run_id == "r1"
    assert pending_by_tool_use_id(state_root, "T2").run_id == "r2"
    assert pending_by_tool_use_id(state_root, "nope") is None


# --- hook-level: bind, observe, write --------------------------------------

def test_background_launch_binds_the_agent_id_and_writes_nothing(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    write_pending(state_root, _pending("r1", "T1"))

    code, _, _ = _launch(state_root, tmp_path, "T1", "AG1")
    assert code == 0

    bound = read_pending(state_root, "r1")
    assert bound is not None, "the Run was written before anything was known about how it ended"
    assert bound.extra["agent_id"] == "AG1" and bound.extra["background"] is True
    assert _runs(state_root) == []


def test_a_stop_is_stored_and_the_run_is_written_when_no_longer_listed(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    write_pending(state_root, _pending("r1", "T1"))
    _launch(state_root, tmp_path, "T1", "AG1")

    # The order the runtime gives: the turn that launched the agent ends while
    # it is running, the agent stops, and a later turn end no longer lists it.
    _end_turn(state_root, tmp_path, listed=["AG1"])
    assert _runs(state_root) == [], "the runtime still lists the agent as running"

    code, _, _ = _stop_agent(state_root, tmp_path, "AG1", "done")
    assert code == 0
    assert _runs(state_root) == [], "a stop attempt is not the end of a Run"
    assert read_pending(state_root, "r1").extra["stop"]["last_message"] == "done"

    _end_turn(state_root, tmp_path, listed=[])
    runs = _runs(state_root)
    assert len(runs) == 1 and runs[0].run_id == "r1" and runs[0].outcome == "ok"
    assert runs[0].agent_id == "AG1" and runs[0].end_evidence == "subagent_stop"
    assert not (pending_dir(state_root) / "r1.json").exists()


def test_fanout_two_same_session_dispatches_do_not_cross_correlate(tmp_path):
    """Two dispatches in flight in one session. Each Run gets its own report."""
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    write_pending(state_root, _pending("r1", "T1", session="sess-A"))
    write_pending(state_root, _pending("r2", "T2", session="sess-A"))  # SAME session

    _launch(state_root, tmp_path, "T1", "AG1")
    _launch(state_root, tmp_path, "T2", "AG2")
    assert read_pending(state_root, "r1").extra["agent_id"] == "AG1"
    assert read_pending(state_root, "r2").extra["agent_id"] == "AG2"

    # The second agent stops first.
    _stop_agent(state_root, tmp_path, "AG2", "report of the second")
    _stop_agent(state_root, tmp_path, "AG1", "report of the first")
    _end_turn(state_root, tmp_path, listed=[])

    by_id = {r.run_id: r for r in _runs(state_root)}
    assert sorted(by_id) == ["r1", "r2"]
    project = state_root.parent.parent
    assert "report of the first" in (project / by_id["r1"].deliverable_path).read_text()
    assert "report of the second" in (project / by_id["r2"].deliverable_path).read_text()
    assert not any(pending_dir(state_root).glob("*.json"))


def test_a_stop_for_an_agent_we_never_dispatched_is_ignored(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    code, out, _ = _stop_agent(state_root, tmp_path, "AG-unknown", "done")
    assert code == 0 and json.loads(out)["continue"] is True
    assert _runs(state_root) == []


# --- file events: who made the call ----------------------------------------

def test_subagent_write_inside_its_project_is_allowed(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    proj = state_root.parent.parent
    write_pending(state_root, _pending("r1", "T1", agent_id="AG1", background=True,
                                       project_root=str(proj)))

    code, out, _ = _invoke("file_event.py", {
        "tool_name": "Write", "hook_event_name": "PreToolUse",
        "agent_id": "AG1", "session_id": "sess-A", "cwd": str(proj),
        "tool_input": {"file_path": str(proj / ".metaensemble/reports/x.md")},
    }, state_root, tmp_path)
    assert code == 0
    assert json.loads(out).get("continue") is True


def test_subagent_write_outside_its_project_is_refused(tmp_path):
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    proj = state_root.parent.parent
    write_pending(state_root, _pending("r1", "T1", agent_id="AG1", background=True,
                                       project_root=str(proj)))

    code, out, _ = _invoke("file_event.py", {
        "tool_name": "Write", "hook_event_name": "PreToolUse",
        "agent_id": "AG1", "session_id": "sess-A", "cwd": str(proj),
        "tool_input": {"file_path": str(tmp_path / "elsewhere.md")},
    }, state_root, tmp_path)
    assert code == 2
    assert json.loads(out)["continue"] is False


def test_no_marker_files_are_written(tmp_path):
    """Releases before 0.4.0 kept a marker per session and per agent under the
    user-level state directory. A whole dispatch now leaves none."""
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    proj = state_root.parent.parent
    _invoke("pre_task.py", {
        "tool_name": "Agent", "session_id": "sess-A", "tool_use_id": "T9", "cwd": str(proj),
        "tool_input": {"subagent_type": "backend", "prompt": "do it"},
    }, state_root, tmp_path)
    _launch(state_root, tmp_path, "T9", "AG9")
    _stop_agent(state_root, tmp_path, "AG9", "done")
    _end_turn(state_root, tmp_path, listed=[])

    assert len(_runs(state_root)) == 1
    markers = tmp_path / ".metaensemble" / "state" / "active-dispatches"
    assert not markers.exists() or not list(markers.iterdir())


def test_direct_write_refused_while_a_typed_dispatch_has_no_run(tmp_path):
    """While a typed dispatch command is being handled and nothing has been
    dispatched, the Coordinator may write a Manifest but not the work itself."""
    state_root = tmp_path / "proj" / ".metaensemble" / "state"
    _seed_ledger(state_root)
    proj = state_root.parent.parent
    transcript = tmp_path / "sess.jsonl"
    transcript.write_text(json.dumps({
        "type": "user", "message": {"role": "user", "content": _COMMAND_TAG},
    }) + "\n")

    def write(path: Path):
        return _invoke("file_event.py", {
            "tool_name": "Write", "hook_event_name": "PreToolUse",
            "session_id": "sess-A", "cwd": str(proj), "transcript_path": str(transcript),
            "tool_input": {"file_path": str(path)},
        }, state_root, tmp_path)

    code, out, _ = write(proj / "src" / "app.py")
    assert code == 2 and json.loads(out)["continue"] is False

    code, out, _ = write(proj / ".metaensemble" / "manifests" / "hm-0001.yaml")
    assert code == 0 and json.loads(out)["continue"] is True

    # Once a dispatch is in flight, the Coordinator is no longer held back.
    write_pending(state_root, _pending("r1", "T1"))
    code, out, _ = write(proj / "src" / "app.py")
    assert code == 0 and json.loads(out)["continue"] is True
