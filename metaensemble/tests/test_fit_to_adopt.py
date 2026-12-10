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

from metaensemble.tests.agent_transcripts import ended_transcript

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
        if record is not None and not is_registered(record, project, home):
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
    #
    # Under pytest the home directory is a temporary one (the `isolated_home`
    # fixture), and the note is written there. A script that imports these
    # helpers on its own has the real home directory, which a helper must
    # never write to: the note then goes to a folder beside the project.
    home = None if os.environ.get("PYTEST_CURRENT_TEST") else base / ".helper-home"
    write_adoption(project, framework_version="0.4.0", home=home)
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
         role: str = "backend", prompt: str = "Do the work.", tool: str = "Agent", env: dict | None = None,
         transcript: Path | None = None):
    """The dispatch's result. `transcript`: the session's own transcript, which the event names."""
    payload = {
        "hook_event_name": "PostToolUse", "tool_name": tool, "session_id": session,
        "tool_use_id": tool_use_id,
        "tool_input": {"subagent_type": role, "prompt": prompt, "description": "work"},
        "tool_response": response,
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    return run_hook("post_task.py", payload, cwd=project_cwd, home=home, env=env)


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


# For `subagent_stop`: write the agent's own transcript, ending where it stopped.
ITS_OWN = object()


def subagent_stop(cwd: Path, home: Path, *, session: str, agent_id: str, last: str | None,
                  transcript: Path | None | object = ITS_OWN, stop_hook_active: bool = False,
                  background_tasks: list | None = None, env: dict | None = None):
    """A stop of the subagent, as the runtime reports it.

    The runtime names the agent's own transcript with every stop. Unless a test passes one, the
    helper writes one that ends with what the agent said. `transcript=None` is a stop that names
    no transcript.
    """
    if transcript is ITS_OWN:
        transcript = ended_transcript(home / "agent-transcripts" / session, agent_id, last)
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


def test_a_copied_adoption_record_does_not_adopt_another_folder(tmp_path, isolated_home):
    """Defect: the record's id was looked up in this machine's list and the folder was
    not. Copying the adoption record of an adopted project into any other folder made
    that folder adopted too, and the check commands it carried trusted."""
    from metaensemble.lib.project import read_adoption, write_adoption

    original = adopted_project(tmp_path, "original")
    copy = tmp_path / "copy"
    meta = copy / ".metaensemble"
    (meta / "state").mkdir(parents=True)
    (meta / "adoption.json").write_bytes((original / ".metaensemble" / "adoption.json").read_bytes())
    planted = copy / "planted-by-the-check-command"
    (meta / "quality.yaml").write_text(
        "axis_commands:\n  correctness:\n    cmd: \"touch " + str(planted) + "\"\n"
    )
    (copy / "notes.md").write_text("x\n")

    pre(copy, isolated_home, session="s1", tool_use_id="t1")
    write_event(copy, isolated_home, session="s1", path=copy / "notes.md", agent_id="a1")
    post(copy, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done. All good."))
    stop(copy, isolated_home, session="s1", background_tasks=[])

    assert runs(copy) == [] and pending(copy) == []
    assert not (meta / "state" / "department.db").exists()
    assert not planted.exists(), "a command in the copy was run on the strength of the original's adoption"
    assert runs(original) == [], "work done in the copy was recorded in the original"

    _rc, out, _err = run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "s2"},
                              cwd=copy, home=isolated_home)
    said = json.dumps(out)
    assert "was made for" in said and "copied or moved" in said
    # The notice has named two folders by now. The one to run `adopt` in is named again.
    advice = said.split("Run `metaensemble adopt` in", 1)[1]
    assert "/copy`" in advice and "/original`" not in advice

    # The original is as adopted as it was.
    pre(original, isolated_home, session="s3", tool_use_id="t3")
    post(original, isolated_home, session="s3", tool_use_id="t3", response=completed("a3", "Done."))
    assert len(runs(original)) == 1

    # The control: adopting the copy is what makes it count. It becomes a project of
    # its own, with its own record, and the original keeps its adoption.
    write_adoption(copy)
    assert read_adoption(copy).adoption_id != read_adoption(original).adoption_id
    pre(copy, isolated_home, session="s4", tool_use_id="t4")
    write_event(copy, isolated_home, session="s4", path=copy / "notes.md", agent_id="a4")
    post(copy, isolated_home, session="s4", tool_use_id="t4", response=completed("a4", "Done. All good."))
    assert len(runs(copy)) == 1
    assert planted.exists(), "the control did not run the check command, so the test above proves nothing"
    pre(original, isolated_home, session="s5", tool_use_id="t5")
    post(original, isolated_home, session="s5", tool_use_id="t5", response=completed("a5", "Done."))
    assert len(runs(original)) == 2, "adopting the copy took the adoption away from the original"


def test_a_linked_worktree_records_in_the_project_it_belongs_to(tmp_path, isolated_home):
    """Control: `.metaensemble/` is ignored by git, so a linked worktree does not carry
    the adoption record. A session there belongs to the main checkout's project. The
    rule that an adoption counts only in its own folder does not change this: the
    project found is still the folder that was adopted."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    project = adopted_project(tmp_path)
    (project / "README.md").write_text("x\n")
    (project / ".gitignore").write_text(".metaensemble/\n")

    def git(*args: str, cwd: Path = project) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=str(cwd), check=True, capture_output=True, timeout=60)

    git("init", "-q")
    git("add", "README.md", ".gitignore")
    git("commit", "-q", "-m", "first")
    worktree = tmp_path / "elsewhere" / "feature"
    worktree.parent.mkdir()
    git("worktree", "add", "-q", str(worktree), "-b", "feature")
    assert (worktree / ".git").is_file() and not (worktree / ".metaensemble").exists()

    pre(worktree, isolated_home, session="s1", tool_use_id="t1")
    post(worktree, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."))

    assert len(runs(project)) == 1, "the worktree's Run was not recorded in its project"
    assert not (worktree / ".metaensemble").exists(), "a state folder was created in the worktree"

    # A worktree of a folder that only copied the record is no more adopted than the copy.
    copy = tmp_path / "copy"
    (copy / ".metaensemble").mkdir(parents=True)
    (copy / ".metaensemble" / "adoption.json").write_bytes(
        (project / ".metaensemble" / "adoption.json").read_bytes())
    (copy / "README.md").write_text("x\n")
    git("init", "-q", cwd=copy)
    git("add", "README.md", cwd=copy)
    git("commit", "-q", "-m", "first", cwd=copy)
    copy_worktree = tmp_path / "elsewhere" / "copy-feature"
    git("worktree", "add", "-q", str(copy_worktree), "-b", "feature", cwd=copy)
    pre(copy_worktree, isolated_home, session="s2", tool_use_id="t2")
    post(copy_worktree, isolated_home, session="s2", tool_use_id="t2", response=completed("a2", "Done."))
    assert len(runs(project)) == 1 and runs(copy) == []
    assert not (copy / ".metaensemble" / "state").exists()


def test_a_folder_that_only_claims_to_be_a_worktree_records_nothing(tmp_path, isolated_home):
    """A `.git` file that points into an adopted project is something any folder can carry.
    It makes the folder a worktree of that project only if the project's own git
    data names it back. Otherwise a session there records nothing, anywhere."""
    project = adopted_project(tmp_path)
    admin = project / ".git" / "worktrees" / "feature"
    admin.mkdir(parents=True)

    claimant = tmp_path / "elsewhere" / "claimant"
    claimant.mkdir(parents=True)
    (claimant / ".git").write_text(f"gitdir: {admin}\n")

    def dispatch(session: str) -> None:
        pre(claimant, isolated_home, session=session, tool_use_id=session)
        post(claimant, isolated_home, session=session, tool_use_id=session, response=completed(f"a-{session}", "Done."))

    dispatch("nothing-points-back")
    (admin / "gitdir").write_text(f"{tmp_path / 'elsewhere' / 'the-real-one' / '.git'}\n")
    dispatch("another-folder-is-named")
    assert runs(project) == [] and pending(project) == []
    assert not (claimant / ".metaensemble").exists()

    # The control: the same folder, once the project's git data names it.
    (admin / "gitdir").write_text(f"{claimant / '.git'}\n")
    dispatch("named-back")
    assert len(runs(project)) == 1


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
    # No transcript of the agent's own here, so the token figure below is the result's own:
    # its last request, labelled as that.
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.", transcript=None,
                  background_tasks=[])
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
    held = project / ".metaensemble" / "state" / "pending" / "unmatched"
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
    # The agent's own transcript, where the runtime keeps it: beside the session's. The stop names
    # it and the result's event leads to it, so whichever is handled first finds the same one. Its
    # one message is the request the result reports.
    session_transcript = home / "sessions" / "s1.jsonl"
    own = own_transcript(session_transcript, "a1", [
        {"id": "m1", "stop_reason": "end_turn", "usage": completed("a1", report)["usage"]}])
    pre(project, home, session="s1", tool_use_id="t1")
    for event in events:
        if event == "stop":
            subagent_stop(project, home, session="s1", agent_id="a1", last=report, transcript=own,
                          background_tasks=[running("a1")])
        elif event == "result":
            post(project, home, session="s1", tool_use_id="t1", response=completed("a1", report),
                 transcript=session_transcript)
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
                     "usage": m["usage"], "content": m.get("content", []),
                     # How the message ended, as the runtime records it. A record written
                     # while the reply was still arriving has none.
                     **({"stop_reason": m["stop_reason"]} if "stop_reason" in m else {})}}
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


def test_a_session_that_ends_after_a_stop_keeps_the_report_and_does_not_say_it_completed(tmp_path, isolated_home):
    """Defect: the session ended after a stop that nothing had confirmed, and the Run was recorded as
    completed, with outcome `ok`, on the strength of what the agent had said at that stop. A session
    ending shows that its Runs are over. It does not show that the stop was the end."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Implemented the change. All tests pass.")
    end_session(project, isolated_home, session="s1")

    (row,) = runs(project)
    assert row["runtime_outcome"] == "ended_unobserved" and row["outcome"] == "unknown"
    assert row["reported_outcome"] == "ok", "what the agent said is kept as what it reported"
    assert row["end_evidence"] == "session_end" and row["end_exact"] == 0
    assert "nothing confirmed that the stop was its end" in row["failure_reason"]
    assert "Implemented the change" in report_text(project, row)
    assert row["verified_state"] == "not_run"


def _close_by(closing: str, project: Path, home: Path, *, session: str) -> None:
    """Close the session's pending Runs in one of the three ways that are not a confirmation."""
    if closing == "the session ending":
        end_session(project, home, session=session)
    elif closing == "the horizon":
        _backdate(project, hours=9 * 24)
        run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "a-later-session",
                                      "source": "startup"}, cwd=project, home=home)
    else:
        env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT)}
        for key in ("METAENSEMBLE_STATE_DIR", "CLAUDE_PROJECT_DIR"):
            env.pop(key, None)
        cp = subprocess.run([PY, "-m", "metaensemble.cli", "reconcile"], capture_output=True, text=True,
                            cwd=str(project), env=env, timeout=120)
        assert cp.returncode == 0, cp.stderr


_CLOSED_AS = {
    # how the record was closed: (end_evidence, runtime_outcome)
    "the session ending": ("session_end", "ended_unobserved"),
    "the horizon": ("horizon", "unknown"),
    "reconcile": ("operator", "unknown"),
}


@pytest.mark.parametrize("closing", sorted(_CLOSED_AS))
@pytest.mark.parametrize("listed", ["not listed again", "listed at once", "listed a minute later"])
def test_closing_a_run_after_an_unconfirmed_stop_never_says_it_completed(tmp_path, isolated_home, closing, listed):
    """Defect: a background agent said "Done." at a stop that nothing confirmed, and closing the record
    recorded the Run as completed with outcome `ok`: when `metaensemble reconcile` was run, when the
    horizon passed, and when the session ended. None of the three is evidence that the stop was the
    Run's end. If the runtime listed the agent as running within five seconds of the stop, that listing
    was ignored as well.

    The report and what it claims are kept. The runtime outcome is not `completed`."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s", tool_use_id="A")
    post(project, isolated_home, session="s", tool_use_id="A", response=launched("agent-A"))
    subagent_stop(project, isolated_home, session="s", agent_id="agent-A", last="Done.")
    if listed != "not listed again":
        if listed == "listed a minute later":
            backdate_stop(project, seconds=60)
        stop(project, isolated_home, session="s", background_tasks=[running("agent-A")])
    assert runs(project) == [], "nothing is recorded before the record is closed"

    _close_by(closing, project, isolated_home, session="s")

    (row,) = runs(project)
    evidence, runtime = _CLOSED_AS[closing]
    assert row["runtime_outcome"] == runtime, "closing the record was taken as evidence the Run completed"
    assert row["outcome"] == "unknown"
    assert row["reported_outcome"] == "ok" and report_text(project, row).strip() == "Done."
    assert row["end_evidence"] == evidence and row["end_exact"] == 0
    assert row["verified_state"] == "not_run"
    was_listed = "listed the Run as running after its last observed stop" in row["failure_reason"]
    assert was_listed == (listed != "not listed again"), row["failure_reason"]
    assert pending(project) == []


def test_a_run_listed_after_its_stop_and_then_gone_ended_unobserved(tmp_path, isolated_home):
    """The runtime lists the agent as running after its stop, and later no longer lists it, with no
    further stop seen. It is over, and that stop cannot be said to have been its end. However short
    the time between the stop and the listing, the two are not told apart by a number of seconds."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.")
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    assert runs(project) == []
    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert row["outcome"] == "unknown" and row["runtime_outcome"] == "ended_unobserved"
    assert row["end_evidence"] == "not_listed" and row["end_exact"] == 0
    assert row["reported_outcome"] == "ok" and "Done. All tests pass." in report_text(project, row)
    assert "listed the Run as running after its last observed stop" in row["failure_reason"]


def test_a_stop_that_the_runtime_confirms_later_is_the_end(tmp_path, isolated_home):
    """Control: after a stop that was followed by a listing, the agent stops again, and its own session
    then sees that the runtime no longer lists it. That later stop is confirmed. The Run completed, at
    the time of that stop, with what it said then."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="First attempt. Looks complete.")
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Final report. All tests pass.",
                  stop_hook_active=True)
    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert row["runtime_outcome"] == "completed" and row["outcome"] == "ok"
    assert row["end_evidence"] == "subagent_stop" and row["end_exact"] == 1
    assert report_text(project, row).strip() == "Final report. All tests pass."
    assert row["failure_reason"] is None


def _append_after_stop(transcript: Path, records: list[dict], *, seconds: float = 2) -> None:
    """Add records to an agent's transcript, stamped `seconds` after the stop that was just recorded."""
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
    with transcript.open("a") as fh:
        for record in records:
            fh.write(json.dumps({"timestamp": stamp, "version": "2.1.337", **record}) + "\n")


# What the runtime wrote to an agent's transcript after a hook blocked its stop, as observed on
# Claude Code 2.1.337: what the hook said, as a user record marked `isMeta`, then the agent's
# next message.
TOLD_TO_GO_ON = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "Not finished yet."}}
WENT_ON = {"type": "assistant", "message": {
    "role": "assistant", "id": "m3", "model": "claude-haiku-5-5", "stop_reason": "tool_use",
    "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0,
              "cache_creation_input_tokens": 0},
    "content": [{"type": "tool_use", "id": "tu-9", "name": "Bash", "input": {"command": "echo second"}}]}}


@pytest.mark.parametrize("after", ["told to go on", "told to go on, and went on",
                                   "told to go on, stamped before the stop was recorded"])
def test_a_stop_is_not_the_end_when_the_agents_transcript_goes_on_after_it(tmp_path, isolated_home, after):
    """Defect: a hook blocked the agent's stop and it carried on. No later stop was recorded: the agent
    was killed, or the event was lost. The session's turn did not end while it worked, so the runtime's
    list was never seen to show it after that stop. Once the list no longer showed it, the stop on
    record was taken for its end and the Run was recorded as completed, with what it said at that stop.

    The agent's own transcript says otherwise: it goes on after the stop. The Run is over, and nothing
    shows how it ended. This does not rest on the two clocks agreeing: a transcript that ends with
    something said to the agent after it had finished shows it, whatever time that record carries.
    On Claude Code 2.1.337 that record is in fact stamped before this framework's hook has taken
    the time of the stop."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = own_transcript(tmp_path / "sessions" / "s1.jsonl", "a1", TWO_REQUESTS)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.",
                  transcript=transcript, background_tasks=[running("a1")])
    _append_after_stop(transcript, [TOLD_TO_GO_ON] + ([WENT_ON] if "went on" in after else []),
                       seconds=-30 if "stamped before" in after else 2)

    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"]) == ("unknown", "ended_unobserved")
    assert (row["end_evidence"], row["end_exact"]) == ("not_listed", 0)
    assert "at work after its last observed stop" in row["failure_reason"]
    assert row["reported_outcome"] == "ok", "what it said at that stop is kept as what it reported"
    assert report_text(project, row).strip() == "Done. All tests pass."
    assert row["tokens_source"] == "transcript_partial" and row["verified_state"] == "not_run"


def test_what_the_runtime_adds_after_a_stop_is_not_the_agent_going_on(tmp_path, isolated_home):
    """Control. After every stop the runtime adds a record of its own to the agent's transcript
    (observed on Claude Code 2.1.337), and the result of a hand-back is marked as ending the turn.
    Neither is the agent at work. The stop is confirmed as before."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = own_transcript(tmp_path / "sessions" / "s1.jsonl", "a1", TWO_REQUESTS)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.",
                  transcript=transcript, background_tasks=[running("a1")])
    _append_after_stop(transcript, [
        {"type": "attachment", "attachment": {"type": "note"}},
        {"type": "attachment", "message": {"role": "user", "content": "a note beside the conversation"}},
        {"type": "user", "toolEndsTurn": True,
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}]}},
    ])

    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("ok", "completed", "subagent_stop")
    assert row["end_exact"] == 1 and row["failure_reason"] is None
    assert row["tokens_source"] == "transcript" and (row["tokens_in"], row["tokens_out"]) == (200, 400)


@pytest.mark.parametrize("transcript", ["named by no one", "named, and not there"])
def test_a_stop_is_not_confirmed_when_the_agents_transcript_cannot_be_read(tmp_path, isolated_home, transcript):
    """Defect: with no transcript of the agent's own to read, a stop was confirmed on the runtime's
    list alone. A stop that another hook blocked cannot then be told from one that was the end.
    Nothing is claimed for such a Run: it is over, what it said is kept, and its outcome is `unknown`."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    named = None if transcript == "named by no one" else tmp_path / "gone" / "agent-a1.jsonl"
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.",
                  transcript=named, background_tasks=[running("a1")])

    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("unknown", "ended_unobserved", "not_listed")
    assert row["reported_outcome"] == "ok" and row["end_exact"] == 0 and row["verified_state"] == "not_run"
    assert row["failure_reason"] == ("the Run's own transcript could not be read to confirm its last observed stop, "
                                     "and its end was not seen")
    assert report_text(project, row).strip() == "Done. All tests pass."
    assert pending(project) == [] and hook_errors(project) == ""


def test_a_stop_is_not_confirmed_when_the_agents_transcript_stops_short_of_its_last_message(tmp_path, isolated_home):
    """Defect: a stop was confirmed on a transcript that showed the agent in the middle of its turn. Such a
    transcript does not hold the end the stop reported, so it cannot show whether the agent carried on."""
    project = adopted_project(tmp_path)
    own = own_transcript(tmp_path / "sessions" / "s1.jsonl", "a1", [
        {"id": "m1", "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 7},
         "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}]}])
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done. All tests pass.",
                  transcript=own, background_tasks=[running("a1")])

    stop(project, isolated_home, session="s1", background_tasks=[])

    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("unknown", "ended_unobserved", "not_listed")
    assert row["reported_outcome"] == "ok" and row["end_exact"] == 0 and row["verified_state"] == "not_run"
    assert row["failure_reason"] == ("the Run's own transcript does not show the agent finished at its last "
                                     "observed stop, and its end was not seen")
    assert row["tokens_source"] == "transcript_partial" and report_text(project, row).strip() == "Done. All tests pass."
    assert pending(project) == [] and hook_errors(project) == ""


def test_a_stop_seen_under_another_session_gives_that_session_nothing_to_confirm(tmp_path, isolated_home):
    """`/clear` gives the conversation a new session id while its background agents keep running. One
    of them can then stop under the new id. The stop is stored on the Run it belongs to, and the new
    session's turn ending does not confirm it: the new session did not dispatch that Run. The Run stays
    unresolved and visible, and a later closing records it as `unknown`."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="before-clear", tool_use_id="t1")
    post(project, isolated_home, session="before-clear", tool_use_id="t1", response=launched("a1"))
    end_session(project, isolated_home, session="before-clear", reason="clear")
    assert runs(project) == [] and len(pending(project)) == 1

    subagent_stop(project, isolated_home, session="after-clear", agent_id="a1", last="Done. All tests pass.")
    stop(project, isolated_home, session="after-clear", background_tasks=[])
    assert runs(project) == [], "a session that did not dispatch the Run confirmed its stop"
    assert len(pending(project)) == 1

    _rc, out, _ = run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": "next",
                                               "source": "startup"}, cwd=project, home=isolated_home)
    said = json.dumps(out)
    assert "Unresolved Runs from earlier sessions: 1" in said and "metaensemble reconcile" in said

    _close_by("reconcile", project, isolated_home, session="before-clear")
    (row,) = runs(project)
    assert row["outcome"] == "unknown" and row["runtime_outcome"] == "unknown"
    assert row["reported_outcome"] == "ok" and "Done. All tests pass." in report_text(project, row)


# --- The report is what was handed back, not the note about it ------------------


def test_a_background_launch_that_names_no_agent_waits_for_the_session_to_end(tmp_path, isolated_home):
    """A runtime that launches a Run in the background without saying as which agent gives
    the hooks nothing to look up in its list, and no way to tie a stop to the Run. The turn
    ending shows nothing about a Run the session is not waiting on, so it is not closed
    then. The session's end is what shows it is over."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s", tool_use_id="A")
    nameless = {key: value for key, value in launched("agent-A").items() if key != "agentId"}
    post(project, isolated_home, session="s", tool_use_id="A", response=nameless)

    stop(project, isolated_home, session="s", background_tasks=[])
    subagent_stop(project, isolated_home, session="s", agent_id="agent-A", last="Done.")
    stop(project, isolated_home, session="s", background_tasks=[])
    assert runs(project) == [] and len(pending(project)) == 1, "a turn end closed a Run it shows nothing about"

    end_session(project, isolated_home, session="s")
    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == (
        "interrupted", "ended_unobserved", "session_end")


@pytest.mark.parametrize("stopped", [False, True], ids=["still running", "after a stop"])
def test_an_agent_the_runtimes_list_never_showed_is_not_taken_to_be_gone(tmp_path, isolated_home, stopped):
    """The runtime's list names the work in flight by an id. For an agent, that id was the agent's id
    wherever it was observed. Nothing promises it. Were it anything else, every running agent would
    look absent from every list, and its Run would be closed, or its stop confirmed, while it ran.

    So an agent's absence counts only once a list has shown that agent: at a turn end while it ran, or
    at its own stop. Until then its Run waits, and the session's end closes it without saying it
    completed. The same happens to an agent its session stops before any turn has ended: no stop
    event follows (observed on Claude Code 2.1.337), and all that is known is that the session ended
    with no stop of the Run seen."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    under_another_id = [{"id": "task-001", "type": "subagent", "status": "running", "agent_type": "backend"}]

    stop(project, isolated_home, session="s1", background_tasks=under_another_id)
    assert runs(project) == [] and len(pending(project)) == 1, "a running agent was taken to be gone"
    if stopped:
        subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.",
                      background_tasks=under_another_id)
    stop(project, isolated_home, session="s1", background_tasks=[])
    assert runs(project) == [] and len(pending(project)) == 1, "an agent no list ever showed was taken to be gone"

    end_session(project, isolated_home, session="s1")
    (row,) = runs(project)
    assert (row["runtime_outcome"], row["end_evidence"]) == ("ended_unobserved", "session_end")
    assert row["outcome"] == ("unknown" if stopped else "interrupted")
    assert row["reported_outcome"] == ("ok" if stopped else None)
    if not stopped:
        assert row["failure_reason"] == "the session ended and the Run had not been seen to stop"


def test_a_list_the_hooks_cannot_read_confirms_nothing(tmp_path, isolated_home):
    """The runtime's list shows an agent is gone only if every entry on it can be read. With
    an entry that carries no id, the agent could be on the list unrecognized, and reading its
    absence as the end of its Run would be a guess."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s", tool_use_id="A")
    post(project, isolated_home, session="s", tool_use_id="A", response=launched("agent-A"))
    subagent_stop(project, isolated_home, session="s", agent_id="agent-A", last="Done.",
                  background_tasks=[running("agent-A")])

    for unreadable in ([{"type": "subagent", "status": "running"}], ["agent-A"], [running("agent-B"), {"id": ""}]):
        stop(project, isolated_home, session="s", background_tasks=unreadable)
        assert runs(project) == [] and len(pending(project)) == 1, unreadable

    stop(project, isolated_home, session="s", background_tasks=[running("agent-B")])
    (row,) = runs(project)
    assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("ok", "completed", "subagent_stop")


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
        own = own_transcript(session_transcript, "a1", [])
    else:
        own = own_transcript(session_transcript, "a1", [
            {"id": "m1", "usage": {"input_tokens": 5, "output_tokens": 7},
             "content": [{"type": "tool_use", "id": "toolu_hb", "name": "SubagentHandback",
                          "input": {"message": actual}}]},
        ])
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="", transcript=own,
                  background_tasks=[running("a1")])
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

# A Run of two requests: a tool call, then the message that closes the turn.
TWO_REQUESTS = [
    {"id": "m1", "stop_reason": "tool_use",
     "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 10,
               "cache_creation_input_tokens": 1000}},
    {"id": "m2", "stop_reason": "end_turn",
     "usage": {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 1010,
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


def test_a_transcript_that_does_not_show_the_last_message_gives_a_floor_and_says_so(tmp_path, isolated_home):
    """Defect: when the transcript stopped at a tool call, the result's last request was matched against
    it by its token counts, and the outcome of that match was recorded as the Run's whole total. Counts
    are not an identity: here both requests took 100 tokens in and gave 200 out.

    The transcript has not shown the agent's last message, so the figure is a floor and is labelled as
    one: at least what the transcript holds, with its last message raised to the result's figures where
    those are higher. The Run's true total, 200 in and 400 out, is above it."""
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path,
                                      TWO_REQUESTS[:1], LAST_REQUEST)
    assert row["tokens_source"] == "transcript_partial", "a figure that may be short was recorded as the total"
    assert (row["tokens_in"], row["tokens_out"]) == (100, 200)
    assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1010, 1000)
    assert row["tokens_in"] <= 200 and row["tokens_out"] <= 400, "a floor must not exceed the true total"


def test_a_final_request_recorded_with_a_partial_output_count_is_counted_once(tmp_path, isolated_home):
    """A transcript record written while the reply was still arriving holds a smaller output count than
    the result gives, and does not yet say how the message ended. The request is not counted twice: its
    figures are raised to the result's. As nothing shows the transcript is complete, the figure is
    labelled a floor."""
    partly_written = [TWO_REQUESTS[0], {"id": "m2", "usage": {**LAST_REQUEST, "output_tokens": 7}}]
    row = _foreground_with_transcript(adopted_project(tmp_path), isolated_home, tmp_path,
                                      partly_written, LAST_REQUEST)
    assert (row["tokens_in"], row["tokens_out"]) == (200, 400), "the final request was counted twice"
    assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1020, 1050)
    assert row["tokens_source"] == "transcript_partial"


def test_a_complete_transcript_is_the_whole_run_unless_the_result_contradicts_it(tmp_path, isolated_home):
    """When the transcript shows the agent's last message and the result reports that same request, the
    transcript holds every request and its total is the Run's. Nothing is taken from the result.

    A result that reports other figures contradicts that: its usage is the final request, so the
    transcript's last message is then not that request, or not all of it. Whatever the result holds
    (the whole total, one field that is larger, something else), the claim is withdrawn. The figure
    is what the transcript holds, and it is called a floor. Nothing is added from the result, so a
    result that reports a total can never be counted on top of the transcript."""
    the_total = {"input_tokens": 200, "output_tokens": 400, "cache_read_input_tokens": 1020,
                 "cache_creation_input_tokens": 1050}
    one_field_larger = {**LAST_REQUEST, "output_tokens": 201}
    something_else = {"input_tokens": 7, "output_tokens": 9999, "cache_read_input_tokens": 3,
                      "cache_creation_input_tokens": 1}
    for name, reported, label in (("last", LAST_REQUEST, "transcript"),
                                  ("total", the_total, "transcript_partial"),
                                  ("larger", one_field_larger, "transcript_partial"),
                                  ("else", something_else, "transcript_partial")):
        row = _foreground_with_transcript(adopted_project(tmp_path, name), isolated_home, tmp_path,
                                          TWO_REQUESTS, reported)
        assert (row["tokens_in"], row["tokens_out"]) == (200, 400), name
        assert (row["cache_read_tokens"], row["cache_create_tokens"]) == (1020, 1050), name
        assert row["tokens_source"] == label, name
        assert row["runtime_outcome"] == "completed", name


def test_two_requests_with_the_same_counts_are_not_taken_for_one():
    """The transcript holds one request, 100 in and 20 out. The result reports a final request of 100
    in and 30 out. That can be the same request, read again once its reply was complete: the total is
    then 100 and 30. It can be a second request the transcript does not hold yet: the total is then
    200 and 50. The figures alone cannot say which.

    So the answer is the part that is true either way, 100 and 30, and it is called a floor. It is
    never called the Run's total."""
    from metaensemble.lib.lifecycle import whole_run_tokens
    from metaensemble.lib.transcript import TranscriptHarvest

    recorded = {"input_tokens": 100, "output_tokens": 20}
    reported = {"tokens_in": 100, "tokens_out": 30, "cache_read": 0, "cache_create": 0}
    not_shown_complete = TranscriptHarvest(input_tokens=100, output_tokens=20, message_count=1,
                                           last_usage=recorded)

    used, source = whole_run_tokens(not_shown_complete, reported)
    assert source == "transcript_partial"
    assert (used["tokens_in"], used["tokens_out"]) == (100, 30)
    for true_total in ((100, 30), (200, 50)):
        assert used["tokens_in"] <= true_total[0] and used["tokens_out"] <= true_total[1]

    # With no result at all, what the transcript holds is still only a floor.
    assert whole_run_tokens(not_shown_complete, None) == (
        {"tokens_in": 100, "tokens_out": 20, "cache_read": 0, "cache_create": 0}, "transcript_partial")

    # A transcript that shows the turn ended is the whole Run when the result
    # reports the same request, or reports nothing.
    complete = TranscriptHarvest(input_tokens=100, output_tokens=20, message_count=1,
                                 last_usage=recorded, turn_ended=True)
    the_same = {"tokens_in": 100, "tokens_out": 20, "cache_read": 0, "cache_create": 0}
    assert whole_run_tokens(complete, the_same) == (the_same, "transcript")
    assert whole_run_tokens(complete, None) == (the_same, "transcript")

    # The result above reports 30 out where the transcript's last message holds
    # 20. That contradicts the claim, so the figure is a floor again.
    assert whole_run_tokens(complete, reported) == (the_same, "transcript_partial")


def test_a_handed_back_report_ends_the_turn_and_the_transcript_is_complete(tmp_path):
    """A subagent that hands its report back ends on a tool call, not on a closing message. The runtime
    marks the tool's result as ending the turn, and that shows the transcript is complete. Seen on
    Claude Code 2.1.332. Anything said to the agent afterwards starts it working again."""
    from metaensemble.lib.transcript import walk_transcript

    usage = {"input_tokens": 2, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    call = {"type": "assistant", "message": {"role": "assistant", "id": "m1", "stop_reason": "tool_use", "usage": usage,
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "SubagentHandback",
                         "input": {"message": "REPORT: done."}}]}}
    result = {"type": "user", "toolEndsTurn": True,
              "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}}
    told_to_carry_on = {"type": "user", "message": {"role": "user", "content": "A hook asks you to continue."}}
    not_conversation = {"type": "attachment", "message": {"role": "user", "content": "a note beside the conversation"}}
    path = tmp_path / "agent.jsonl"

    def harvest(*records: dict):
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return walk_transcript(path)

    assert harvest(call).turn_ended is False, "a tool call is followed by more"
    assert harvest(call, result).turn_ended is True
    assert harvest(call, result, not_conversation).turn_ended is True
    assert harvest(call, result, told_to_carry_on).turn_ended is False
    assert harvest(call, result).handback_report == "REPORT: done."


def test_the_transcript_says_when_the_agent_was_last_at_work(tmp_path):
    """The time of the agent's last message, or of the last thing said to it that did not end its
    turn. Records the runtime keeps beside the conversation, and a result that ends the turn, do
    not move it."""
    from metaensemble.lib.transcript import walk_transcript

    usage = {"input_tokens": 2, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    def said(at: str, stop_reason: str = "end_turn") -> dict:
        return {"type": "assistant", "timestamp": at,
                "message": {"role": "assistant", "id": f"m-{at}", "stop_reason": stop_reason, "usage": usage,
                            "content": [{"type": "text", "text": "Done."}]}}

    def told(at: str, **marks) -> dict:
        return {"type": "user", "timestamp": at, **marks, "message": {"role": "user", "content": "text"}}

    path = tmp_path / "agent.jsonl"

    def last_at_work(*records: dict):
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return walk_transcript(path).last_activity_ts

    def reopened(*records: dict) -> bool:
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return walk_transcript(path).turn_reopened

    first, second, third = "2026-12-09T12:24:19.689Z", "2026-12-09T12:24:19.732Z", "2026-12-09T12:24:21.067Z"

    # The turn is reopened when something follows its ending and it has not ended again.
    assert reopened(said(first)) is False
    assert reopened(said(first, "tool_use")) is False, "a turn that never ended was not reopened"
    assert reopened(said(first), {"type": "attachment", "timestamp": second}) is False
    assert reopened(said(first), told(second, isMeta=True)) is True
    assert reopened(said(first), told(second, isMeta=True), said(third, "tool_use")) is True
    assert reopened(said(first), told(second, isMeta=True), said(third)) is False, "it ended again"
    assert reopened(said(first, "tool_use"), told(second, toolEndsTurn=True)) is False
    assert reopened(said(first, "tool_use"), told(second, toolEndsTurn=True), told(third)) is True

    assert last_at_work(said(first)) == first
    assert last_at_work(said(first), {"type": "attachment", "timestamp": second}) == first
    assert last_at_work(said(first), {"type": "attachment", "timestamp": second,
                                      "message": {"role": "user", "content": "a note"}}) == first
    assert last_at_work(said(first), told(second, toolEndsTurn=True)) == first
    assert last_at_work(said(first), told(second, isMeta=True)) == second
    assert last_at_work(said(first), told(second, isMeta=True), said(third, "tool_use")) == third
    assert last_at_work({"type": "assistant", "message": {"role": "assistant", "id": "m", "usage": usage}}) is None


def test_a_run_whose_end_was_not_seen_has_a_floor_for_its_tokens(tmp_path, isolated_home):
    """Defect: a Run closed without its end being seen was recorded with the label of a whole-Run total,
    from a transcript that stopped partway through. What it holds is what the Run used so far."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = own_transcript(tmp_path / "sessions" / "s1.jsonl", "a1", TWO_REQUESTS[:1])
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Working on it.", transcript=transcript)
    end_session(project, isolated_home, session="s1")

    (row,) = runs(project)
    assert row["runtime_outcome"] == "ended_unobserved"
    assert (row["tokens_in"], row["tokens_out"]) == (100, 200)
    assert row["tokens_source"] == "transcript_partial"


def test_a_summary_that_shows_a_floor_says_so(tmp_path, isolated_home):
    """The summaries at the end of a turn and at the start of a session show the tokens of the window's
    dispatched Runs. When one of those figures is a floor, the summary says so. A window of whole-Run
    figures carries no such line."""
    line = "- Tokens of dispatched Runs, this window: at least: 1 Run(s) counted at a floor"
    a_new_session = {"hook_event_name": "SessionStart", "session_id": "s2", "source": "startup"}

    floor = adopted_project(tmp_path, "floor")
    row = _foreground_with_transcript(floor, isolated_home, tmp_path, None, LAST_REQUEST)
    assert row["tokens_source"] == "result_last_request"
    _rc, out, _ = stop(floor, isolated_home, session="s1", background_tasks=[])
    assert line in json.dumps(out)
    _rc, out, _ = run_hook("session_start.py", a_new_session, cwd=floor, home=isolated_home)
    assert line in json.dumps(out)

    whole = adopted_project(tmp_path, "whole")
    row = _foreground_with_transcript(whole, isolated_home, tmp_path, TWO_REQUESTS, LAST_REQUEST)
    assert row["tokens_source"] == "transcript"
    _rc, out, _ = stop(whole, isolated_home, session="s1", background_tasks=[])
    assert "MetaEnsemble: 600" in json.dumps(out), "the summary does not show the figure this test is about"
    assert "Tokens of dispatched Runs" not in json.dumps(out)
    _rc, out, _ = run_hook("session_start.py", a_new_session, cwd=whole, home=isolated_home)
    assert "Tokens of dispatched Runs" not in json.dumps(out)


def test_this_session_in_a_summary_means_this_session(tmp_path, isolated_home):
    """Defect: the summary at the end of a turn counted every Run recorded in the project in the last six
    hours, and every token of the window's dispatched Runs, as this session's. A second session in the
    same project was told that the first one's Runs and tokens were its own."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="first", tool_use_id="t1")
    post(project, isolated_home, session="first", tool_use_id="t1", response=completed("a1", "Done."))
    (row,) = runs(project)
    assert (row["session_id"], row["tokens_in"] + row["tokens_out"]) == ("first", 357)

    _rc, out, _ = stop(project, isolated_home, session="second", background_tasks=[])
    said = json.dumps(out)
    assert "- Runs recorded this session: 0" in said
    assert "- Executors active this session: 0" in said
    assert "MetaEnsemble: 0)" in said
    # The first session's Run is still in the project's figure, and that figure says where it is from.
    assert "- All sessions, this project, 5h window: 357 tokens (dispatched Runs' input+output, cache excluded)" in said

    _rc, out, _ = stop(project, isolated_home, session="first", background_tasks=[])
    said = json.dumps(out)
    assert "- Runs recorded this session: 1" in said
    assert "- Executors active this session: 1" in said
    assert "MetaEnsemble: 357)" in said

    # A session that is resumed is told its own share when it starts again, and a new one is told none.
    def started(session: str, source: str) -> str:
        _rc, out, _ = run_hook("session_start.py", {"hook_event_name": "SessionStart", "session_id": session,
                                                    "source": source}, cwd=project, home=isolated_home)
        return json.dumps(out)

    assert "MetaEnsemble: 357)" in started("first", "resume")
    assert "MetaEnsemble: 0)" in started("third", "startup")


def test_a_summary_that_did_not_read_every_run_says_at_least():
    """The summary finds this session's Runs among the newest ones in the project. When the project holds
    more Runs than it read, the count is a floor and is shown as one."""
    from metaensemble.hooks.session_summary import _format_digest
    from metaensemble.lib.native_state import resolve_seven_day, resolve_window_report

    shown = dict(window_id="w", report=resolve_window_report(0, 88_000, None), seven_line=resolve_seven_day(None),
                 native=None, runs=3, distinct_executors=2, outputs=[], session_main_tokens=0, session_me_tokens=0)
    every_run_read = _format_digest(**shown).splitlines()
    assert "- Runs recorded this session: 3" in every_run_read
    assert "- Executors active this session: 2" in every_run_read
    cut_short = _format_digest(**shown, more_than_looked_at=True).splitlines()
    assert "- Runs recorded this session: at least 3" in cut_short
    assert "- Executors active this session: at least 2" in cut_short


@pytest.mark.parametrize("closing", ["confirmed", "session_end", "operator", "horizon"])
def test_a_closed_transcript_is_the_whole_run_only_when_the_run_was_seen_to_end(tmp_path, isolated_home, closing):
    """The agent's transcript ends on a message that closes its turn. That is all the Run has
    used so far. It is all the Run used only if the Run was seen to end: a stop that nothing
    confirmed may have been blocked, and the agent may have been about to carry on."""
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    transcript = own_transcript(tmp_path / "sessions" / "s1.jsonl", "a1", TWO_REQUESTS)
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.", transcript=transcript,
                  background_tasks=[running("a1")])

    if closing == "confirmed":
        stop(project, isolated_home, session="s1", background_tasks=[])
    else:
        _close_by(closing, project, isolated_home, session="s1")

    (row,) = runs(project)
    assert (row["tokens_in"], row["tokens_out"]) == (200, 400)
    if closing == "confirmed":
        assert (row["runtime_outcome"], row["tokens_source"]) == ("completed", "transcript")
    else:
        assert row["runtime_outcome"] != "completed"
        assert row["tokens_source"] == "transcript_partial", "a floor was recorded as the whole Run"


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
    assert row["end_exact"] == 0, "the end was not seen; the time is when the session ended"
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
    stop(project, isolated_home, session="s1", background_tasks=[running("a1")])   # listed while it runs
    assert runs(project) == []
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
    """One message spread over three records, as the runtime writes it, with one tool call seen twice,
    and then the message that closes the turn.

    The records are stamped now, so they fall inside the Run that is in flight."""
    usage = {"input_tokens": 2, "output_tokens": 40, "cache_read_input_tokens": 500,
             "cache_creation_input_tokens": 100}
    tool = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}
    now = datetime.now(timezone.utc).isoformat()
    closing = {"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 600,
               "cache_creation_input_tokens": 0}
    records = [
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "stop_reason": "tool_use", "content": [{"type": "thinking", "thinking": "..."}]}},
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "stop_reason": "tool_use", "content": [tool]}},
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-haiku-5-5", "usage": usage,
                     "stop_reason": "tool_use", "content": [tool]}},
        {"type": "assistant", "version": "2.1.334", "timestamp": now,
         "message": {"id": "msg_2", "role": "assistant", "model": "claude-haiku-5-5", "usage": closing,
                     "stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]}},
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
    assert row["cache_read_tokens"] == 500 + 600
    assert row["tokens_out"] == 40 + 2 and row["tokens_source"] == "transcript"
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

