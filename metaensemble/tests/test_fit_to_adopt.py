"""Acceptance tests for the adoption boundary and truthful Run records.

Every test drives the real hook entry points as subprocesses, the way the
installed launcher does, with payloads shaped like the ones the runtime
sends. Nothing about correlation or finalization is mocked.

Two kinds of test live here:

- A *defect* test asserts the correct behavior for a defect that existed at
  0.3.0. It failed there for the reason named in its docstring.
- A *control* test protects behavior that already worked and must keep
  working.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable


# --- Helpers ---------------------------------------------------------------


# Projects built by `adopted_project`. An adoption counts only on the machine
# it was made on, which for a hook is the home directory it is run with.
_ADOPTED: list[Path] = []


def _adopt_on(home: Path) -> None:
    """Make every project built here an adoption made on the machine `home` stands for."""
    from metaensemble.lib.project import is_registered, read_adoption, register_adoption

    for project in _ADOPTED:
        record = read_adoption(project)
        if record is not None and not is_registered(record, home):
            register_adoption(record, project, home)


def run_hook(name: str, payload: dict, *, cwd: Path, home: Path, env: dict | None = None):
    """Invoke one hook exactly as the launcher does. Returns (exit, stdout-json, stderr)."""
    _adopt_on(home)
    full_env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT)}
    for key in ("METAENSEMBLE_STATE_DIR", "CLAUDE_PROJECT_DIR"):
        full_env.pop(key, None)
    full_env.update(env or {})
    payload = {"cwd": str(cwd), **payload}
    cp = subprocess.run(
        [PY, "-m", "metaensemble.cli", "hook", name],
        input=json.dumps(payload), capture_output=True, text=True,
        cwd=str(cwd), env=full_env, timeout=180,
    )
    try:
        out = json.loads(cp.stdout) if cp.stdout.strip() else {}
    except json.JSONDecodeError:
        out = {"_raw": cp.stdout}
    return cp.returncode, out, cp.stderr


def adopted_project(base: Path, name: str = "proj") -> Path:
    """A project that has adopted the framework: state folders plus the adoption record."""
    project = base / name
    meta = project / ".metaensemble"
    from metaensemble.lib.project import write_adoption

    for sub in ("state", "manifests", "hooks"):
        (meta / sub).mkdir(parents=True, exist_ok=True)
    # The act of adopting: the record, and this machine's note of it. A hook
    # is run with a home directory of its own, and `run_hook` notes the
    # adoption there too.
    write_adoption(project, framework_version="0.4.0")
    _ADOPTED.append(project)
    return project


def runs(project: Path) -> list[dict]:
    db = project / ".metaensemble" / "state" / "department.db"
    if not db.exists():
        return []
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT r.*, e.role_id AS role_id, e.alias AS alias FROM runs r "
            "JOIN executors e ON e.executor_id = r.executor_id ORDER BY r.started_ts, r.run_id"
        )]
    except sqlite3.Error:
        rows = []
    con.close()
    return rows


def pending(project: Path) -> list[Path]:
    return sorted((project / ".metaensemble" / "state" / "pending").glob("*.json"))


def report_text(project: Path, row: dict) -> str:
    """The recorded output of a Run, wherever the Run points at it."""
    path = row.get("deliverable_path")
    if path:
        p = Path(path)
        p = p if p.is_absolute() else project / p
        if p.exists():
            return p.read_text()
    ref = row.get("deliverable_ref_json")
    if ref:
        return str(json.loads(ref).get("value") or "")
    return ""


def pre(project_cwd: Path, home: Path, *, session: str, tool_use_id: str, role: str = "backend",
        prompt: str = "Do the work.", tool: str = "Agent", env: dict | None = None):
    return run_hook("pre_task.py", {
        "hook_event_name": "PreToolUse", "tool_name": tool, "session_id": session,
        "tool_use_id": tool_use_id,
        "tool_input": {"subagent_type": role, "prompt": prompt, "description": "work"},
    }, cwd=project_cwd, home=home, env=env)


def post(project_cwd: Path, home: Path, *, session: str, tool_use_id: str, response,
         role: str = "backend", prompt: str = "Do the work.", tool: str = "Agent", env: dict | None = None):
    return run_hook("post_task.py", {
        "hook_event_name": "PostToolUse", "tool_name": tool, "session_id": session,
        "tool_use_id": tool_use_id,
        "tool_input": {"subagent_type": role, "prompt": prompt, "description": "work"},
        "tool_response": response,
    }, cwd=project_cwd, home=home, env=env)


def completed(agent_id: str, text: str, **extra) -> dict:
    """A foreground Agent result, as observed on Claude Code 2.1.334."""
    return {
        "status": "completed", "agentId": agent_id, "agentType": "backend",
        "content": [{"type": "text", "text": text}],
        "resolvedModel": "claude-haiku-5-5",
        "totalTokens": 4321, "totalToolUseCount": 2, "totalDurationMs": 1500,
        "usage": {"input_tokens": 12, "output_tokens": 345,
                  "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 964},
        **extra,
    }


def launched(agent_id: str) -> dict:
    """A background launch result, as observed on Claude Code 2.1.334."""
    return {"status": "async_launched", "agentId": agent_id, "isAsync": True,
            "description": "work", "prompt": "Do the work.", "outputFile": "/dev/null",
            "resolvedModel": "claude-haiku-5-5"}


def subagent_stop(cwd: Path, home: Path, *, session: str, agent_id: str, last: str | None,
                  transcript: Path | None = None, stop_hook_active: bool = False,
                  background_tasks: list | None = None, env: dict | None = None):
    payload = {"hook_event_name": "SubagentStop", "session_id": session, "agent_id": agent_id,
               "agent_type": "backend", "stop_hook_active": stop_hook_active,
               "last_assistant_message": last}
    if transcript is not None:
        payload["agent_transcript_path"] = str(transcript)
    if background_tasks is not None:
        payload["background_tasks"] = background_tasks
        payload["session_crons"] = []
    return run_hook("subagent_stop.py", payload, cwd=cwd, home=home, env=env)


def stop(cwd: Path, home: Path, *, session: str, background_tasks: list | None, env: dict | None = None):
    payload = {"hook_event_name": "Stop", "session_id": session, "stop_hook_active": False,
               "last_assistant_message": "ok"}
    if background_tasks is not None:
        payload["background_tasks"] = background_tasks
        payload["session_crons"] = []
    return run_hook("session_summary.py", payload, cwd=cwd, home=home, env=env)


def running(agent_id: str) -> dict:
    return {"id": agent_id, "type": "subagent", "status": "running",
            "description": "work", "agent_type": "backend"}


def write_event(cwd: Path, home: Path, *, session: str, path: Path, agent_id: str | None,
                event: str = "PostToolUse", transcript: Path | None = None):
    payload = {"hook_event_name": event, "tool_name": "Write", "session_id": session,
               "tool_input": {"file_path": str(path), "content": "x"},
               "tool_response": {"type": "create", "filePath": str(path)}}
    if agent_id:
        payload["agent_id"] = agent_id
        payload["agent_type"] = "backend"
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    return run_hook("file_event.py", payload, cwd=cwd, home=home)


# --- Part a: where the framework writes ------------------------------------


def test_session_in_subfolder_uses_the_adopted_project(tmp_path, isolated_home):
    """Defect: a session whose working directory was a subfolder got its own state folder there."""
    project = adopted_project(tmp_path)
    sub = project / "app"
    sub.mkdir()
    env = {"CLAUDE_PROJECT_DIR": str(project)}
    run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "s1", "source": "startup"},
             cwd=sub, home=isolated_home, env=env)
    pre(sub, isolated_home, session="s1", tool_use_id="t1", env=env)
    post(sub, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."), env=env)

    assert not (sub / ".metaensemble").exists(), "a state folder was created in the subfolder"
    assert len(runs(project)) == 1, "the Run was not recorded in the adopted project"


def test_no_project_state_without_adoption(tmp_path, isolated_home):
    """Defect: every hook created project state in whatever folder the session was in."""
    folder = tmp_path / "never-adopted"
    (folder / "reports").mkdir(parents=True)
    env = {"CLAUDE_PROJECT_DIR": str(folder)}
    report = folder / "reports" / "note.md"
    report.write_text("# note\n")
    results = [
        run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "s1", "source": "startup"},
                 cwd=folder, home=isolated_home, env=env),
        pre(folder, isolated_home, session="s1", tool_use_id="t1", env=env),
        post(folder, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."), env=env),
        write_event(folder, isolated_home, session="s1", path=report, agent_id=None),
        run_hook("deliverable_sync.py", {"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1",
                                         "tool_input": {"file_path": str(report)}},
                 cwd=folder, home=isolated_home, env=env),
        subagent_stop(folder, isolated_home, session="s1", agent_id="a1", last="Done.", env=env),
        stop(folder, isolated_home, session="s1", background_tasks=[], env=env),
    ]
    assert all(rc == 0 for rc, _out, _err in results), [r[0] for r in results]
    assert not (folder / ".metaensemble").exists(), "project state was created in a folder that never adopted"


def test_cwd_moved_out_falls_back_to_session_project(tmp_path, isolated_home):
    """Defect: after `cd` to a folder outside the project, the dispatch was recorded there."""
    project = adopted_project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {"CLAUDE_PROJECT_DIR": str(project)}
    pre(elsewhere, isolated_home, session="s1", tool_use_id="t1", env=env)
    post(elsewhere, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."), env=env)

    assert not (elsewhere / ".metaensemble").exists()
    assert len(runs(project)) == 1


def test_state_folder_alone_is_not_adoption(tmp_path, isolated_home):
    """Defect: any folder holding `.metaensemble/state` was treated as a project."""
    project = adopted_project(tmp_path)
    stray = project / "app"
    (stray / ".metaensemble" / "state").mkdir(parents=True)      # a stray folder, no adoption record
    src = stray / "src"
    src.mkdir()
    env = {"CLAUDE_PROJECT_DIR": str(project)}
    pre(src, isolated_home, session="s1", tool_use_id="t1", env=env)
    post(src, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."), env=env)

    assert len(runs(project)) == 1, "the Run did not land in the adopted project"
    assert not (stray / ".metaensemble" / "state" / "department.db").exists(), "the stray folder was used"
    assert not (src / ".metaensemble").exists()

    lone = tmp_path / "lone-stray"
    (lone / ".metaensemble" / "state").mkdir(parents=True)
    pre(lone, isolated_home, session="s2", tool_use_id="t2", env={"CLAUDE_PROJECT_DIR": str(lone)})
    assert not (lone / ".metaensemble" / "state" / "department.db").exists()


def test_a_folder_cannot_adopt_itself(tmp_path, isolated_home):
    """A cloned repository can ship `.metaensemble/adoption.json`, and a `quality.yaml`
    whose check commands the gate would run. The hooks act on an adoption only if it
    was made on this machine, so such a folder is inert until the user adopts it."""
    project = tmp_path / "cloned"
    meta = project / ".metaensemble"
    (meta / "state").mkdir(parents=True)
    (meta / "adoption.json").write_text(json.dumps({
        "schema": 1, "adopted_at": "2026-11-01T00:00:00+00:00",
        "framework_version": "0.4.0", "adoption_id": "made-somewhere-else",
    }))
    planted = project / "planted-by-the-check-command"
    (meta / "quality.yaml").write_text(
        "axis_commands:\n  correctness:\n    cmd: \"touch " + str(planted) + "\"\n"
    )
    (project / "notes.md").write_text("x\n")

    pre(project, isolated_home, session="s1", tool_use_id="t1")
    write_event(project, isolated_home, session="s1", path=project / "notes.md", agent_id="a1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done. All good."))
    stop(project, isolated_home, session="s1", background_tasks=[])

    assert runs(project) == [] and pending(project) == []
    assert not (meta / "state" / "department.db").exists()
    assert not planted.exists(), "a command shipped with the folder was run"

    _rc, out, _err = run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "s2"},
                              cwd=project, home=isolated_home)
    assert "was not made on this machine" in json.dumps(out)
    assert "metaensemble adopt" in json.dumps(out)

    # The control: once the user adopts the folder, the same dispatch is recorded and
    # its check command runs. Adopting is the decision to trust what the folder holds.
    from metaensemble.lib.project import write_adoption

    write_adoption(project)
    pre(project, isolated_home, session="s3", tool_use_id="t3")
    write_event(project, isolated_home, session="s3", path=project / "notes.md", agent_id="a3")
    post(project, isolated_home, session="s3", tool_use_id="t3", response=completed("a3", "Done. All good."))
    assert len(runs(project)) == 1
    assert planted.exists(), "the control did not run the check command, so the test above proves nothing"


def test_launcher_ignores_package_in_cwd(tmp_path):
    """Defect: the launcher imported `metaensemble` from the session's folder, not the install."""
    from metaensemble.lib.installer import _runner_text

    decoy = tmp_path / "decoy"
    (decoy / "metaensemble").mkdir(parents=True)
    (decoy / "metaensemble" / "__init__.py").write_text("")
    (decoy / "metaensemble" / "cli.py").write_text("print('DECOY-PACKAGE')\n")
    launcher = tmp_path / "me-run"
    launcher.write_text(_runner_text(PY))
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    cp = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, cwd=str(decoy), env=env, timeout=60)
    assert "DECOY-PACKAGE" not in cp.stdout, "the launcher ran the package found in the current folder"
    assert "metaensemble" in cp.stdout.lower()


def _transcript_with(tmp_path: Path, records: list[dict]) -> Path:
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


# The detector's two patterns, assembled here so that this file's own text never contains them.
_SHORT = "<command-name>" + "/dispatch" + "</command-name>"
_LONG = "ARGUMENTS" + ": x\nWhen the Principal invokes `/" + "dispatch`, follow the Coordinator " + "protocol."


def test_dispatch_detector_ignores_tool_output(tmp_path, isolated_home):
    """Defect: tool output containing the detector's phrases blocked every file edit in the session."""
    project = adopted_project(tmp_path)
    target = project / "notes.txt"
    tool_result = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_x", "content": f"source code: {_SHORT}\n{_LONG}"}]}}
    transcript = _transcript_with(tmp_path, [tool_result])
    rc, out, _ = write_event(project, isolated_home, session="s1", path=target, agent_id=None,
                             event="PreToolUse", transcript=transcript)
    assert rc == 0 and out.get("continue") is not False, "a tool result was mistaken for a dispatch command"


def test_dispatch_detector_still_sees_a_typed_command(tmp_path, isolated_home):
    """Control: while a typed dispatch command is being handled, a direct edit is still refused."""
    project = adopted_project(tmp_path)
    target = project / "notes.txt"
    typed = {"type": "user", "message": {"role": "user", "content": f"{_SHORT}\n<command-args>do it</command-args>"}}
    transcript = _transcript_with(tmp_path, [typed])
    rc, out, _ = write_event(project, isolated_home, session="s1", path=target, agent_id=None,
                             event="PreToolUse", transcript=transcript)
    assert rc == 2 and out.get("continue") is False


# --- Part b: what a Run record says ----------------------------------------


def test_foreground_result_with_agent_id_is_recorded(tmp_path, isolated_home):
    """Defect: on today's runtime a foreground result carries an agentId and its stop comes
    first, so the Run was never written."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.", background_tasks=[])
    post(project, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."))
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1, "the foreground Run was not written"
    row = rows[0]
    assert row["outcome"] == "ok"
    assert row["runtime_outcome"] == "completed"
    assert row["tokens_out"] == 345 and row["tokens_source"] == "result_last_request"
    assert row["agent_id"] == "a1" and row["end_exact"] == 1
    assert pending(project) == []


def test_two_foreground_results_are_not_swapped(tmp_path, isolated_home):
    """Defect (A5): a result was matched to the newest pending Run of the session, not to its own."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t-back", role="backend", tool="Task")
    pre(project, isolated_home, session="s1", tool_use_id="t-front", role="frontend", tool="Task")
    post(project, isolated_home, session="s1", tool_use_id="t-back", role="backend", tool="Task",
         response={"content": [{"type": "text", "text": "Error: build failed with exit code 2."}]})
    post(project, isolated_home, session="s1", tool_use_id="t-front", role="frontend", tool="Task",
         response={"content": [{"type": "text", "text": "Frontend finished cleanly."}]})

    by_role = {r["role_id"]: r for r in runs(project)}
    assert set(by_role) == {"backend", "frontend"}
    assert by_role["backend"]["outcome"] == "failed"
    assert by_role["frontend"]["outcome"] == "ok"
    assert "Frontend" in report_text(project, by_role["frontend"])


def end_session(cwd: Path, home: Path, *, session: str, reason: str = "other"):
    return run_hook("session_end.py", {
        "hook_event_name": "SessionEnd", "session_id": session, "reason": reason,
    }, cwd=cwd, home=home)


# What identifies a Run or says when a hook happened to fire. Everything else
# is the record, and must not depend on the order events were handled in.
_NOT_THE_RECORD = ("run_id", "executor_id", "task_id", "alias", "started_ts", "ended_ts", "window_id",
                   "deliverable_path", "deliverable_ref_json")


def _the_record(project: Path) -> dict:
    rows = runs(project)
    assert len(rows) == 1, f"expected one Run, found {len(rows)}"
    record = {key: value for key, value in rows[0].items() if key not in _NOT_THE_RECORD}
    record["report"] = report_text(project, rows[0])
    log = project / ".metaensemble" / "hooks" / "log.jsonl"
    record["hook_errors"] = log.read_text() if log.exists() else ""
    held = project / ".metaensemble" / "state" / "pending" / "unmatched-stops"
    record["left_behind"] = sorted(p.name for p in pending(project)) + (
        sorted(p.name for p in held.iterdir()) if held.exists() else []
    )
    return record


FOREGROUND_ORDERS = {
    "as observed": ["stop", "result", "turn"],
    "the result first": ["result", "stop", "turn"],
    "everything twice": ["stop", "stop", "result", "result", "turn", "turn"],
    "no stop at all": ["result", "turn"],
    "again after the write": ["stop", "result", "turn", "stop", "result", "turn", "end"],
}

BACKGROUND_ORDERS = {
    "as observed": ["launch", "turn-while-running", "stop", "turn"],
    "no turn end while it ran": ["launch", "stop", "turn"],
    "everything twice": ["launch", "launch", "turn-while-running", "stop", "stop", "turn", "turn"],
    "the stop handled before the launch": ["stop", "launch", "turn"],
    "again after the write": ["launch", "stop", "turn", "stop", "launch", "turn", "end"],
}


def _play(project: Path, home: Path, events: list[str]) -> dict:
    report = "Implemented the change. All tests pass."
    pre(project, home, session="s1", tool_use_id="t1")
    for event in events:
        if event == "stop":
            subagent_stop(project, home, session="s1", agent_id="a1", last=report, background_tasks=[running("a1")])
        elif event == "result":
            post(project, home, session="s1", tool_use_id="t1", response=completed("a1", report))
        elif event == "launch":
            post(project, home, session="s1", tool_use_id="t1", response=launched("a1"))
        elif event == "turn-while-running":
            stop(project, home, session="s1", background_tasks=[running("a1")])
        elif event == "turn":
            stop(project, home, session="s1", background_tasks=[])
        elif event == "end":
            end_session(project, home, session="s1")
        else:
            raise AssertionError(event)
    return _the_record(project)


def test_foreground_events_in_any_order_give_the_same_record(tmp_path, isolated_home):
    """Events handled twice, or in another order, must not change what is recorded."""
    records = {
        name: _play(adopted_project(tmp_path, f"fg-{index}"), isolated_home, events)
        for index, (name, events) in enumerate(FOREGROUND_ORDERS.items())
    }
    expected = records["as observed"]
    assert expected["outcome"] == "ok" and expected["end_evidence"] == "tool_result"
    assert expected["report"].strip() == "Implemented the change. All tests pass."
    assert expected["hook_errors"] == "" and expected["left_behind"] == []
    for name, record in records.items():
        assert record == expected, f"`{name}` gave a different record"


def test_background_events_in_any_order_give_the_same_record(tmp_path, isolated_home):
    """The same for a background dispatch, including a stop that is handled
    before the launch that ties its agent to the Run."""
    records = {
        name: _play(adopted_project(tmp_path, f"bg-{index}"), isolated_home, events)
        for index, (name, events) in enumerate(BACKGROUND_ORDERS.items())
    }
    expected = records["as observed"]
    assert expected["outcome"] == "ok" and expected["end_evidence"] == "subagent_stop"
    assert expected["runtime_outcome"] == "completed" and expected["end_exact"] == 1
    assert expected["report"].strip() == "Implemented the change. All tests pass."
    assert expected["hook_errors"] == "" and expected["left_behind"] == []
    for name, record in records.items():
        assert record == expected, f"`{name}` gave a different record"


def hook_errors(project: Path) -> str:
    log = project / ".metaensemble" / "hooks" / "log.jsonl"
    return log.read_text() if log.exists() else ""


def failure(cwd: Path, home: Path, *, session: str, tool_use_id: str, error: str = "the agent crashed"):
    return run_hook("post_task.py", {
        "hook_event_name": "PostToolUseFailure", "tool_name": "Agent", "session_id": session,
        "tool_use_id": tool_use_id, "error": error,
        "tool_input": {"subagent_type": "backend", "prompt": "Do the work.", "description": "work"},
    }, cwd=cwd, home=home)


def handback(cwd: Path, home: Path, *, session: str, agent_id: str, text: str):
    """The subagent delivers its report through the hand-back tool."""
    return run_hook("post_task.py", {
        "hook_event_name": "PostToolUse", "tool_name": "SubagentHandback", "session_id": session,
        "agent_id": agent_id, "agent_type": "backend", "tool_use_id": f"handback-{agent_id}",
        "tool_input": {"message": text}, "tool_response": {"ok": True},
    }, cwd=cwd, home=home)


def own_transcript(session_transcript: Path, agent_id: str, messages: list[dict]) -> Path:
    """The subagent's own transcript, where the runtime keeps it: beside the session's."""
    session_transcript.parent.mkdir(parents=True, exist_ok=True)
    session_transcript.touch()
    own = session_transcript.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
    own.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    records = [
        {"type": "assistant", "version": "2.1.336", "timestamp": now,
         "message": {"role": "assistant", "id": m["id"], "model": "claude-haiku-5-5",
                     "usage": m["usage"], "content": m.get("content", [])}}
        for m in messages
    ]
    own.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return own


def backdate_stop(project: Path, seconds: float) -> None:
    """Make the stop on every pending Run older, as if time had passed since it."""
    for path in pending(project):
        data = json.loads(path.read_text())
        stop_seen = (data.get("extra") or {}).get("stop")
        if stop_seen:
            stop_seen["ts"] = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
            path.write_text(json.dumps(data))


# --- A result belongs to its own dispatch and to no other ---------------------


@pytest.mark.parametrize("variant", ["same prompt", "different prompts", "a result that names no agent", "a failure"])
def test_a_second_delivery_never_takes_another_dispatchs_place(tmp_path, isolated_home, variant):
    """Defect: a result delivered twice, while another dispatch of the session was waiting, was handed to
    that dispatch. The waiting Run was recorded with the first one's result and agent, and its own result
    then had nowhere to go."""
    project = adopted_project(tmp_path)
    other_prompt = "Do the other work." if variant == "different prompts" else "Do the work."
    pre(project, isolated_home, session="s", tool_use_id="A")
    pre(project, isolated_home, session="s", tool_use_id="B", prompt=other_prompt)

    def deliver_first() -> None:
        if variant == "a failure":
            failure(project, isolated_home, session="s", tool_use_id="A")
        elif variant == "a result that names no agent":
            post(project, isolated_home, session="s", tool_use_id="A",
                 response={"content": [{"type": "text", "text": "A finished."}]})
        else:
            post(project, isolated_home, session="s", tool_use_id="A", response=completed("agent-A", "A finished."))

    deliver_first()
    deliver_first()

    rows = runs(project)
    assert len(rows) == 1, "the second delivery wrote a second Run"
    assert rows[0]["tool_use_id"] == "A"
    assert rows[0]["outcome"] == ("failed" if variant == "a failure" else "ok")
    assert len(pending(project)) == 1, "the waiting dispatch was used up by the second delivery"
    assert hook_errors(project) == "", "a second delivery is not an error"

    post(project, isolated_home, session="s", tool_use_id="B", prompt=other_prompt,
         response=completed("agent-B", "B finished."))
    by_call = {r["tool_use_id"]: r for r in runs(project)}
    assert set(by_call) == {"A", "B"}
    assert by_call["B"]["agent_id"] == "agent-B" and "B finished." in report_text(project, by_call["B"])
    assert pending(project) == []


def test_a_result_with_no_id_is_matched_only_when_exactly_one_dispatch_fits(tmp_path, isolated_home):
    """A runtime that sends no id for the dispatch call: the result goes to the one waiting dispatch with
    the same prompt and Role, and otherwise to none."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s", tool_use_id="A", prompt="First task.")
    pre(project, isolated_home, session="s", tool_use_id="B", prompt="Second task.")

    def result_without_id(prompt: str, text: str) -> None:
        run_hook("post_task.py", {
            "hook_event_name": "PostToolUse", "tool_name": "Task", "session_id": "s",
            "tool_input": {"subagent_type": "backend", "prompt": prompt},
            "tool_response": {"content": [{"type": "text", "text": text}]},
        }, cwd=project, home=isolated_home)

    result_without_id("A task nobody dispatched.", "Not ours.")
    assert runs(project) == [] and len(pending(project)) == 2, "a result that fits no dispatch was given to one"
    assert "post-task-no-pending" in hook_errors(project)

    result_without_id("Second task.", "Second done.")
    (row,) = runs(project)
    assert row["tool_use_id"] == "B" and "Second done." in report_text(project, row)

    result_without_id("First task.", "First done.")
    assert {r["tool_use_id"] for r in runs(project)} == {"A", "B"} and pending(project) == []


def test_a_second_delivery_with_no_id_is_recognized_by_its_agent(tmp_path, isolated_home):
    """A runtime that sends no id for the dispatch call, and a result delivered twice. The second delivery
    names an agent whose Run is already recorded, so it is not handed to a dispatch with the same prompt."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s", tool_use_id="A", prompt="The same task.")

    def result_without_id() -> None:
        run_hook("post_task.py", {
            "hook_event_name": "PostToolUse", "tool_name": "Agent", "session_id": "s",
            "tool_input": {"subagent_type": "backend", "prompt": "The same task."},
            "tool_response": completed("agent-A", "First done."),
        }, cwd=project, home=isolated_home)

    result_without_id()
    (row,) = runs(project)
    assert row["agent_id"] == "agent-A" and row["tool_use_id"] == "A"

    pre(project, isolated_home, session="s", tool_use_id="B", prompt="The same task.")
    result_without_id()                 # delivered again, with B now the only dispatch waiting
    assert len(runs(project)) == 1, "a second delivery was recorded as another dispatch's Run"
    assert len(pending(project)) == 1, "the waiting dispatch lost its place"
    assert "post-task-no-pending" not in hook_errors(project), "a second delivery is not an error"


# --- A stop is not the end until the Run's own session confirms it ------------


def test_another_session_starting_does_not_close_a_run_whose_stop_was_blocked(tmp_path, isolated_home):
    """Defect: a background agent tried to stop, another hook kept it running, and the next session
    opened in the project recorded it as completed, with the time of that first attempt as its exact end."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="old", tool_use_id="A")
    post(project, isolated_home, session="old", tool_use_id="A", response=launched("agent-A"))
    subagent_stop(project, isolated_home, session="old", agent_id="agent-A", last="First attempt finished.")
    stop(project, isolated_home, session="old", background_tasks=[running("agent-A")])
    assert runs(project) == []

    _rc, out, _ = run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "new",
                                               "source": "startup"}, cwd=project, home=isolated_home)
    assert runs(project) == [], "another session starting closed a Run that was still going"
    assert len(pending(project)) == 1
    assert "Unresolved Runs from earlier sessions: 1" in json.dumps(out)

    # The agent finishes for good, and its own session sees that it is gone.
    subagent_stop(project, isolated_home, session="old", agent_id="agent-A",
                  last="Final report. All tests pass.")
    stop(project, isolated_home, session="old", background_tasks=[])
    (row,) = runs(project)
    assert report_text(project, row).strip() == "Final report. All tests pass."
    assert row["end_evidence"] == "subagent_stop" and row["end_exact"] == 1
    assert pending(project) == []

    run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "newer"},
             cwd=project, home=isolated_home)
    assert len(runs(project)) == 1, "the Run was recorded twice"


def test_a_session_that_ends_after_a_stop_keeps_the_report_and_no_exact_end(tmp_path, isolated_home):
    """The session ends after a stop that nothing confirmed. The report stands. The time of the stop is
    not recorded as the end: the Run is closed with "ended by"."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Implemented the change. All tests pass.")
    end_session(project, isolated_home, session="s1")

    (row,) = runs(project)
    assert row["outcome"] == "ok" and row["reported_outcome"] == "ok" and row["runtime_outcome"] == "completed"
    assert row["end_evidence"] == "session_end" and row["end_exact"] == 0
    assert "Implemented the change" in report_text(project, row)


def test_a_run_still_listed_well_after_its_stop_was_not_ended_by_it(tmp_path, isolated_home):
    """The runtime lists the agent as running long after its stop: the stop did not end the Run. When the
    session then ends, the Run was still going. What it said at that stop is kept as its output."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="First attempt. Looks complete.")
    backdate_stop(project, seconds=60)
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    assert runs(project) == []
    end_session(project, isolated_home, session="s1")

    (row,) = runs(project)
    assert row["outcome"] == "interrupted" and row["runtime_outcome"] == "ended_unobserved"
    assert row["end_evidence"] == "session_end" and row["end_exact"] == 0
    assert "did not end it" in row["failure_reason"]
    assert "First attempt" in report_text(project, row)


def test_a_turn_ending_in_the_same_instant_as_the_stop_changes_nothing(tmp_path, isolated_home):
    """The runtime's list can still name an agent whose stop is being handled at that moment. That is not
    evidence that it carried on."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.")
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert row["outcome"] == "ok" and row["end_evidence"] == "subagent_stop" and row["end_exact"] == 1


# --- The report is what was handed back, not the note about it ------------------


@pytest.mark.parametrize("seen_by", ["the hand-back hook", "the transcript only"])
def test_a_foreground_handback_report_is_not_replaced_by_the_note(tmp_path, isolated_home, seen_by):
    """Defect: a subagent that hands its report back returns only a short note as its result. The note was
    saved as the Run's report and the report itself was dropped."""
    project = adopted_project(tmp_path)
    actual = "REPORT: migrated the billing table. 14 tests pass."
    session_transcript = tmp_path / "sessions" / "s1.jsonl"
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    if seen_by == "the hand-back hook":
        handback(project, isolated_home, session="s1", agent_id="a1", text=actual)
        own_transcript(session_transcript, "a1", [])
    else:
        own_transcript(session_transcript, "a1", [
            {"id": "m1", "usage": {"input_tokens": 5, "output_tokens": 7},
             "content": [{"type": "tool_use", "id": "toolu_hb", "name": "SubagentHandback",
                          "input": {"message": actual}}]},
        ])
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="", background_tasks=[running("a1")])
    run_hook("post_task.py", {
        "hook_event_name": "PostToolUse", "tool_name": "Agent", "session_id": "s1", "tool_use_id": "t1",
        "transcript_path": str(session_transcript),
        "tool_input": {"subagent_type": "backend", "prompt": "Do the work."},
        "tool_response": completed("a1", "Report delivered via SubagentHandback."),
    }, cwd=project, home=isolated_home)

    (row,) = runs(project)
    assert report_text(project, row).strip() == actual, "the note about the hand-back was saved as the report"
    assert json.loads(row["deliverable_ref_json"])["source"] == "handback"
    assert row["outcome"] == "ok" and row["reported_outcome"] == "ok"
    held = project / ".metaensemble" / "state" / "pending" / "unmatched"
    assert not held.exists() or list(held.iterdir()) == []

    # The Executor's history, and relaunch, point at the report that was recovered.
    pre(project, isolated_home, session="s2", tool_use_id="t2")
    _rc, out, _ = _subagent_start(project, isolated_home, session="s2", agent_id="a2")
    context = (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""
    assert row["deliverable_path"] in context
    assert actual in (project / row["deliverable_path"]).read_text()


def test_ordinary_foreground_content_is_still_the_report(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Renamed the module. Done."))
    (row,) = runs(project)
    assert report_text(project, row).strip() == "Renamed the module. Done."
    assert json.loads(row["deliverable_ref_json"])["source"] == "result"


def test_a_background_handback_wins_over_the_closing_message(tmp_path, isolated_home):
    """At its stop, a subagent that handed its report back has a closing message that is not the report."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    handback(project, isolated_home, session="s1", agent_id="a1", text="REPORT: rewrote the parser. All tests pass.")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="I have delivered my report.",
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert report_text(project, row).strip() == "REPORT: rewrote the parser. All tests pass."
    assert json.loads(row["deliverable_ref_json"])["source"] == "handback"


def test_after_a_blocked_stop_the_last_handback_is_the_report(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    handback(project, isolated_home, session="s1", agent_id="a1", text="DRAFT: half of it is done.")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Delivered.")
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])     # it was told to carry on
    handback(project, isolated_home, session="s1", agent_id="a1", text="FINAL: all of it is done. All tests pass.")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Delivered.", stop_hook_active=True)
    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert report_text(project, row).strip() == "FINAL: all of it is done. All tests pass."


# --- Token totals are for the Run, not for its last request ---------------------

TWO_REQUESTS = [
    {"id": "m1", "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 10,
                           "cache_creation_input_tokens": 1000}},
    {"id": "m2", "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 1010,
                           "cache_creation_input_tokens": 50}},
]
LAST_REQUEST = {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 1010,
                "cache_creation_input_tokens": 50}


def _foreground_with_transcript(project: Path, home: Path, tmp_path: Path, messages: list[dict] | None,
                                usage: dict) -> dict:
    session_transcript = tmp_path / "sessions" / f"{project.name}.jsonl"
    pre(project, home, session="s1", tool_use_id="t1")
    if messages is not None:
        own_transcript(session_transcript, "a1", messages)
    else:
        session_transcript.parent.mkdir(parents=True, exist_ok=True)
        session_transcript.touch()
    run_hook("post_task.py", {
        "hook_event_name": "PostToolUse", "tool_name": "Agent", "session_id": "s1", "tool_use_id": "t1",
        "transcript_path": str(session_transcript),
        "tool_input": {"subagent_type": "backend", "prompt": "Do the work."},
        "tool_response": completed("a1", "Done.", usage=usage),
    }, cwd=project, home=home)
    (row,) = runs(project)
    return row


def test_token_totals_cover_the_whole_run_however_it_was_dispatched(tmp_path, isolated_home):
    """Defect: for a dispatch the session waited on, the totals were taken from the result's usage, which
    covers the last request only. A Run of two requests was recorded with half its tokens, and differently
    from the same Run dispatched in the background."""
    # The runtime writes a message as several records. Each request is still counted once.
    as_written = [TWO_REQUESTS[0], TWO_REQUESTS[0], TWO_REQUESTS[1], TWO_REQUESTS[1], TWO_REQUESTS[1]]
    foreground = _foreground_with_transcript(adopted_project(tmp_path, "fg"), isolated_home, tmp_path,
                                             as_written, LAST_REQUEST)

    project = adopted_project(tmp_path, "bg")
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = own_transcript(tmp_path / "sessions" / "bg.jsonl", "a1", as_written)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.", transcript=transcript,
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])
    (background,) = runs(project)

    for row in (foreground, background):
        assert (row["tokens_in"], row["tokens_out"]) == (200, 400), "the totals are not for the whole Run"
        assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1020, 1050)
        assert row["tokens_source"] == "transcript"


def test_the_last_request_alone_is_recorded_as_just_that(tmp_path, isolated_home):
    """With no transcript of the agent's own, the result's usage is all there is. It is recorded, and
    labelled as the last request and not as the Run's total."""
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path, None, LAST_REQUEST)
    assert (row["tokens_in"], row["tokens_out"]) == (100, 200)
    assert row["tokens_source"] == "result_last_request"


def test_a_last_request_the_transcript_does_not_hold_yet_is_added_once(tmp_path, isolated_home):
    """The result can arrive before the transcript holds the final message. That request is then added to
    what the transcript holds, and not when the transcript already has it."""
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path,
                                      TWO_REQUESTS[:1], LAST_REQUEST)
    assert (row["tokens_in"], row["tokens_out"]) == (200, 400)
    assert row["tokens_source"] == "transcript_plus_last_request"


def test_a_final_request_recorded_with_a_partial_output_count_is_counted_once(tmp_path, isolated_home):
    """A transcript record written while the reply was still arriving can hold a smaller output count than
    the result gives for the same request. It is the same request, known by what went into it: its input
    is counted once, and its output is the final count."""
    partly_written = [TWO_REQUESTS[0], {"id": "m2", "usage": {**LAST_REQUEST, "output_tokens": 7}}]
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path,
                                      partly_written, LAST_REQUEST)
    assert (row["tokens_in"], row["tokens_out"]) == (200, 400), "the final request was counted twice"
    assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1020, 1050)
    assert row["tokens_source"] == "transcript"


def test_a_result_that_reports_the_whole_total_is_not_added_to_it(tmp_path, isolated_home):
    """A result whose figures are the transcript's own totals is that same total, and not one more
    request to add."""
    the_total = {"input_tokens": 200, "output_tokens": 400, "cache_read_input_tokens": 1020,
                 "cache_creation_input_tokens": 1050}
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path,
                                      TWO_REQUESTS, the_total)
    assert (row["tokens_in"], row["tokens_out"]) == (200, 400), "the total was added to itself"
    assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1020, 1050)
    assert row["tokens_source"] == "transcript"


def test_a_cleared_or_resumed_session_is_not_an_end(tmp_path, isolated_home):
    """`/clear` and a resume fire SessionEnd too. They say nothing about whether the
    session's subagents ended, so nothing is written until the session really ends."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))

    for reason in ("clear", "resume"):
        end_session(project, isolated_home, session="s1", reason=reason)
        assert runs(project) == [] and len(pending(project)) == 1, reason

    end_session(project, isolated_home, session="s1", reason="other")
    (row,) = runs(project)
    assert row["outcome"] == "interrupted" and row["end_evidence"] == "session_end"
    assert row["end_exact"] == 0, "the end was not seen; the time is an upper bound"
    assert pending(project) == []


def _backdate(project: Path, hours: float) -> None:
    for path in pending(project):
        data = json.loads(path.read_text())
        data["started_ts"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        path.write_text(json.dumps(data))


def test_live_background_run_is_not_swept(tmp_path, isolated_home):
    """Defect (A6): a background Run older than an hour was recorded as interrupted while still running."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    _backdate(project, hours=2)

    run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "another", "source": "startup"},
             cwd=project, home=isolated_home)
    assert runs(project) == [], "a running Run was swept at another session's start"
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    assert runs(project) == [], "a Run the runtime lists as running was written"

    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Finished the job.",
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])
    rows = runs(project)
    assert len(rows) == 1 and rows[0]["outcome"] == "ok"
    assert "Finished the job." in report_text(project, rows[0])


def test_blocked_stop_is_recorded_once_with_the_final_report(tmp_path, isolated_home):
    """Defect: a Run was written at its first stop attempt, so a blocked stop left a premature record."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="First attempt.",
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    assert runs(project) == [], "the Run was written while the runtime still listed it as running"

    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Final report after the check.",
                  stop_hook_active=True, background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])
    stop(project, isolated_home, session="s1", background_tasks=[])        # a repeated event changes nothing
    rows = runs(project)
    assert len(rows) == 1
    assert "Final report" in report_text(project, rows[0])


def test_unobserved_end_is_unknown_not_interrupted(tmp_path, isolated_home):
    """Defect: a Run whose end nobody saw was recorded as interrupted, with an invented duration."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    stop(project, isolated_home, session="s1", background_tasks=[])     # no longer listed, and no stop was seen

    rows = runs(project)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "unknown"
    assert rows[0]["runtime_outcome"] == "ended_unobserved"
    assert rows[0]["end_exact"] == 0


def test_handback_report_is_captured(tmp_path, isolated_home):
    """Defect: a report delivered through the hand-back tool was lost, and the Run recorded no output."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    run_hook("post_task.py", {"hook_event_name": "PostToolUse", "tool_name": "SubagentHandback",
                              "session_id": "s1", "agent_id": "a1", "agent_type": "backend",
                              "tool_use_id": "t-handback",
                              "tool_input": {"message": "REPORT: migrated the billing table; 14 tests pass."},
                              "tool_response": {"ok": True}},
             cwd=project, home=isolated_home)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="", background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1
    assert "migrated the billing table" in report_text(project, rows[0])
    assert rows[0]["outcome"] == "ok" and rows[0]["reported_outcome"] == "ok"


def _agent_transcript(tmp_path: Path) -> Path:
    """One message spread over three records, as the runtime writes it, with one tool call seen twice.

    The records are stamped now, so they fall inside the Run that is in flight."""
    usage = {"input_tokens": 2, "output_tokens": 40, "cache_read_input_tokens": 500,
             "cache_creation_input_tokens": 100}
    tool = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}
    now = datetime.now(timezone.utc).isoformat()
    records = [
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "content": [{"type": "thinking", "thinking": "..."}]}},
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "content": [tool]}},
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "content": [tool]}},
    ]
    path = tmp_path / "agent-a1.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def test_usage_counted_once_per_message(tmp_path, isolated_home):
    """Defect: usage was summed per transcript record, so one message counted two or three times."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = _agent_transcript(tmp_path)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.",
                  transcript=transcript, background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1
    row = rows[0]
    assert row["cache_create_tokens"] == 100, "usage was counted once per record, not once per message"
    assert row["cache_read_tokens"] == 500
    assert row["tokens_out"] == 40 and row["tokens_source"] == "transcript"
    tools = {t["name"]: t["count"] for t in json.loads(row["tool_use_json"])}
    assert tools == {"Bash": 1}
    assert row["runtime_version"] == "2.1.334"


def test_main_session_write_is_not_attributed(tmp_path, isolated_home):
    """Defect: files the main session wrote while a background Run was in flight were recorded as that Run's."""
    project = adopted_project(tmp_path)
    mine = project / "coordinator_notes.py"
    theirs = project / "work.py"
    mine.write_text("x = 1\n")
    theirs.write_text("y = 2\n")
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    write_event(project, isolated_home, session="s1", path=mine, agent_id=None)
    write_event(project, isolated_home, session="s1", path=theirs, agent_id="a1")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.", background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1
    assert json.loads(rows[0]["files_touched_json"]) == ["work.py"]


def test_reported_success_is_not_verified_success(tmp_path, isolated_home):
    """Defect: an agent's own claim of success was the only outcome a Run had."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="All done. Every test passes.",
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1
    row = rows[0]
    assert row.get("verified_state") == "not_run", "a claim with nothing checked must not read as verified"
    assert row["reported_outcome"] == "ok"
    assert row["runtime_outcome"] == "completed"


def test_subagent_write_outside_the_project_is_blocked(tmp_path, isolated_home):
    """Control: a subagent may not write outside the project it was dispatched in."""
    project = adopted_project(tmp_path)
    outside = tmp_path / "outside.txt"
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    rc, out, _ = write_event(project, isolated_home, session="s1", path=outside, agent_id="a1", event="PreToolUse")
    assert rc == 2 and out.get("continue") is False


def test_stale_marker_does_not_block_another_session(tmp_path, isolated_home):
    """Defect: a marker left by a dispatch that never finished blocked another session's writes."""
    project = adopted_project(tmp_path)
    outside = tmp_path / "outside.txt"
    pre(project, isolated_home, session="abandoned", tool_use_id="t1")        # never finalized
    rc, out, _ = write_event(project, isolated_home, session="someone-else", path=outside, agent_id=None,
                             event="PreToolUse")
    assert rc == 0 and out.get("continue") is not False, "a main-session write was blocked by a leftover marker"


# --- Part c: what the gate checks ------------------------------------------


def _project_with_tests(base: Path, test_body: str, name: str = "gated") -> Path:
    project = adopted_project(base, name)
    (project / "mod.py").write_text("def f():\n    return 1\n")
    (project / "test_mod.py").write_text(textwrap.dedent(test_body))
    return project


def _axis(axes, name):
    return next(a for a in axes if a.name == name)


def test_correctness_axis_uses_exit_status(tmp_path):
    """Defect (A1): a suite with failures and no passes, or one that could not be collected, read as passing."""
    from metaensemble.lib.config import load_quality_config
    from metaensemble.lib.quality_runners import run_correctness

    config = load_quality_config().correctness
    all_fail = _project_with_tests(tmp_path, """
        def test_a():
            assert False
        def test_b():
            assert False
    """, "allfail")
    axis = run_correctness([all_fail / "mod.py"], config, all_fail)
    assert "all tests pass" not in " ".join(axis.findings), "two failing tests and no passes read as passing"
    assert axis.status == "failed"

    broken = _project_with_tests(tmp_path, """
        import module_that_does_not_exist
        def test_a():
            assert True
    """, "broken")
    axis = run_correctness([broken / "mod.py"], config, broken)
    assert "all tests pass" not in " ".join(axis.findings), "a suite that could not be collected read as passing"
    assert axis.status == "failed"

    passing = _project_with_tests(tmp_path, """
        def test_a():
            assert True
    """, "passing")
    axis = run_correctness([passing / "mod.py"], config, passing)
    assert axis.status == "passed"


def test_unavailable_axis_is_not_clear():
    """Defect (A2): when no check could run, the gate said every configured axis was clear."""
    from metaensemble.lib.config import load_quality_config
    from metaensemble.lib.quality_gate import build_decision
    from metaensemble.lib.quality_runners import run_all_axes

    axes = run_all_axes([], load_quality_config(), Path.cwd())      # nothing to check: every axis is skipped
    decision = build_decision(axes)
    assert "clear" not in decision.summary.lower(), "no check ran, and the gate still said every axis was clear"
    assert all(a.status == "not_run" for a in axes)
    assert decision.verified_state == "not_run"


def test_gate_runs_in_project_root(tmp_path, monkeypatch):
    """Defect: declared files were looked up from the hook's folder, so nothing was checked and all was 'clear'."""
    from metaensemble.lib.config import load_quality_config
    from metaensemble.lib.quality_runners import run_all_axes

    project = adopted_project(tmp_path, "rooted")
    (project / "bad.py").write_text("import os, sys\nimport subprocess\nsubprocess.call('ls ' + sys.argv[1], shell=True)\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    from metaensemble.lib.cost_gate import GateState

    axes = run_all_axes([Path("bad.py")], load_quality_config(), project)
    security = _axis(axes, "security")
    assert security.state != GateState.AUTO, f"the security check did not see the file: {security.findings}"
    assert security.status == "failed"
    missing = run_all_axes([Path("not_there.py")], load_quality_config(), project)
    assert _axis(missing, "security").status == "not_run"


def test_every_finished_run_has_a_gate_result(tmp_path, isolated_home):
    """Defect: the gate ran only for Runs with a Manifest that declared deliverables, which was 4% of them."""
    project = adopted_project(tmp_path)
    work = project / "work.py"
    work.write_text("def g():\n    return 2\n")
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    write_event(project, isolated_home, session="s1", path=work, agent_id="a1")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Wrote work.py.",
                  background_tasks=[running("a1")])
    stop(project, isolated_home, session="s1", background_tasks=[])

    rows = runs(project)
    assert len(rows) == 1
    row = rows[0]
    assert row["quality_state"] is not None, "the Run has no gate result"
    names = [a["name"] for a in json.loads(row["quality_findings_json"])["axes"]]
    assert names[:5] == ["correctness", "security", "maintainability", "complexity", "coverage"]
    assert row["verified_state"] in {"verified", "failed", "partial"}


# --- Continuity: an Executor carries its history ---------------------------


def _subagent_start(cwd: Path, home: Path, *, session: str, agent_id: str, role: str = "backend"):
    return run_hook("subagent_start.py", {
        "hook_event_name": "SubagentStart", "session_id": session,
        "agent_id": agent_id, "agent_type": role,
    }, cwd=cwd, home=home)


def test_standing_executor_gets_its_history(tmp_path, isolated_home):
    """Defect (A3): nothing carried an Executor's history into its next dispatch."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1",
         response=completed("a1", "Chose ISO-8601 timestamps for the public API. Done."))
    first = runs(project)[0]

    # The same Role is dispatched again, in a later session: the standing Executor is reused.
    pre(project, isolated_home, session="s2", tool_use_id="t2")
    _rc, out, _ = _subagent_start(project, isolated_home, session="s2", agent_id="a2")
    context = (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""
    assert "Your history on this project" in context, "the Executor was handed no history"
    assert first["alias"] in context
    assert first["deliverable_path"] in context, "the history does not point at the saved report"
    assert "ok (reported)" in context, "a reported success must not read as verified"
    assert "ISO-8601" not in context, "the history carries pointers, not report contents"
    assert "ISO-8601" in (project / first["deliverable_path"]).read_text()

    # A Role dispatched for the first time has no history to carry.
    pre(project, isolated_home, session="s3", tool_use_id="t3", role="frontend")
    _rc, out, _ = _subagent_start(project, isolated_home, session="s3", agent_id="a3", role="frontend")
    assert "hookSpecificOutput" not in out


def test_relaunch_renders_recorded_history(tmp_path, isolated_home):
    """Defect (A3): relaunch showed an Executor's identity and last-run statistics, and nothing it had done."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1",
         response=completed("a1", "## Summary\nChose ISO-8601 timestamps for the public API.\n"))
    pre(project, isolated_home, session="s2", tool_use_id="t2")
    post(project, isolated_home, session="s2", tool_use_id="t2",
         response=completed("a2", "## Summary\nMoved the retry policy into one module.\n"))
    alias = runs(project)[0]["alias"]

    env = {**os.environ, "HOME": str(isolated_home), "PYTHONPATH": str(ROOT)}
    env.pop("METAENSEMBLE_STATE_DIR", None)

    def relaunch(*flags: str) -> str:
        cp = subprocess.run([PY, "-m", "metaensemble.cli", "relaunch", alias, *flags],
                            capture_output=True, text=True, cwd=str(project), env=env, timeout=120)
        assert cp.returncode == 0, cp.stderr
        return cp.stdout

    cheap = relaunch()
    assert "History (2 Run(s)" in cheap, "relaunch shows no history"
    assert "retry policy" in cheap, "relaunch does not summarize the most recent report"
    assert "ISO-8601" not in cheap           # the cheap form points at older reports, it does not load them
    assert cheap.count("report: ") >= 2

    full = relaunch("--full")
    assert "ISO-8601" in full and "retry policy" in full


def test_consensus_majority_is_the_largest_group():
    """Defect (A8): the first reviewer's position was taken as the majority."""
    from metaensemble.lib.dispatch import synthesize_consensus

    approve = "## Summary\nVerdict: approve\nNo issues found.\n"
    reject = "## Summary\nVerdict: reject\nSQL injection on line 14.\n"
    result = synthesize_consensus([approve, reject, reject])
    assert result.majority_position is not None
    assert "reject" in result.majority_position.lower(), "the first reviewer was taken as the majority"
    assert len(result.minority_positions) == 1 and "approve" in result.minority_positions[0].lower()
    assert "Majority (2 of 3: Reviewer 2, Reviewer 3)" in result.combined_summary
    assert "Dissent (1 of 3: Reviewer 1)" in result.combined_summary

    split = synthesize_consensus([approve, reject])
    assert split.majority_position is None and len(split.minority_positions) == 2


def test_ledger_writes_no_mirror(tmp_path, isolated_home):
    """The second copy of every Run (`runs.jsonl`) is no longer written."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."))
    assert len(runs(project)) == 1
    assert not (project / ".metaensemble" / "state" / "runs.jsonl").exists()

