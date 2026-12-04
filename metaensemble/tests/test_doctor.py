"""Tests for the doctor module and the `metaensemble doctor` CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


from metaensemble.lib.doctor import (
    check_hook_log,
    check_ledger_recording_health,
    check_pending_sidecar_hygiene,
    check_project_state,
    check_schemas,
    check_window_capacity_calibrated,
    render_report,
    run_doctor,
)


REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _write_settings(home: Path, hooks: dict | None) -> Path:
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    payload = {"hooks": hooks} if hooks is not None else {}
    settings.write_text(json.dumps(payload))
    return settings


# --- C1: .pth files -------------------------------------------------------


def test_check_pth_files_skipped_after_wheel_installs(monkeypatch):
    """C1 returns SKIP regardless of state.

    The old check looked for the macOS UF_HIDDEN flag on the editable
    install's `.pth` file. The supported install is now a wheel; the
    `.pth` file does not exist, so the check is meaningless. Kept with
    its ID stable so doctor still emits the row but always SKIP.
    """
    from metaensemble.lib import doctor

    result = doctor.check_pth_files()
    assert result.check_id == "C1"
    assert result.status == "SKIP"
    assert "deprecated" in result.detail.lower()


def test_check_pth_files_skip_accepts_fix_flag():
    """The fix flag is accepted for API stability and ignored."""
    from metaensemble.lib import doctor

    result = doctor.check_pth_files(fix=True)
    assert result.status == "SKIP"


def test_check_hook_wiring_missing_settings(monkeypatch, tmp_path):
    """C2 returns WARN when ~/.claude/settings.json does not exist."""
    from metaensemble.lib import doctor
    monkeypatch.setattr(doctor, "_claude_settings_path",
                        lambda: tmp_path / "missing-settings.json")
    result = doctor.check_hook_wiring()
    assert result.status == "WARN"


def test_check_hook_wiring_all_paths_exist(monkeypatch, tmp_path):
    """C2 returns OK when every hook command points at existing paths."""
    from metaensemble.lib import doctor
    interp = tmp_path / "python"
    interp.write_text("#!/bin/sh\n")
    interp.chmod(0o755)
    script = tmp_path / "hook.py"
    script.write_text("#!/usr/bin/env python\n")

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({
        "hooks": {
            "SessionStart": [{
                "matcher": "*",
                "hooks": [{"type": "command",
                           "command": f"'{interp}' '{script}'"}],
            }],
        }
    }))
    monkeypatch.setattr(doctor, "_claude_settings_path", lambda: settings_path)
    result = doctor.check_hook_wiring()
    assert result.status == "OK"


def test_check_hook_wiring_missing_script_returns_fail(monkeypatch, tmp_path):
    """C2 returns FAIL when a referenced hook script is absent."""
    from metaensemble.lib import doctor
    interp = tmp_path / "python"
    interp.write_text("#!/bin/sh\n")
    interp.chmod(0o755)

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({
        "hooks": {
            "PreToolUse": [{
                "matcher": "Task",
                "hooks": [{"type": "command",
                           "command": f"'{interp}' '{tmp_path}/missing.py'"}],
            }],
        }
    }))
    monkeypatch.setattr(doctor, "_claude_settings_path", lambda: settings_path)
    result = doctor.check_hook_wiring()
    assert result.status == "FAIL"
    assert "missing.py" in result.detail


# --- C3: schemas ---------------------------------------------------------


def test_check_schemas_all_load():
    """The shipped JSON schemas should always compile cleanly."""
    result = check_schemas()
    assert result.status == "OK"


# --- C4: project state ---------------------------------------------------


def test_check_project_state_missing_state_dir_returns_warn(tmp_path, monkeypatch):
    """C4 returns WARN when .metaensemble/state is absent in cwd."""
    monkeypatch.chdir(tmp_path)
    result = check_project_state()
    assert result.status == "WARN"


def test_check_project_state_initialized_returns_ok(tmp_path, monkeypatch):
    """C4 returns OK when init was run."""
    monkeypatch.chdir(tmp_path)
    # Invoke init through the CLI to materialize the state dir.
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    subprocess.run(
        [sys.executable, "-m", "metaensemble.cli", "init"],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
        check=True,
    )
    result = check_project_state()
    assert result.status == "OK"


def test_check_project_state_corrupted_db_returns_fail(tmp_path, monkeypatch):
    """C4 returns FAIL when the SQLite file is unreadable."""
    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / ".metaensemble" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "department.db").write_bytes(b"not a sqlite file")
    result = check_project_state()
    assert result.status == "FAIL"


def test_check_project_state_open_permission_error_returns_warn(tmp_path, monkeypatch):
    """C4 should not label sandbox/permission open failures as corruption."""
    import sqlite3

    monkeypatch.chdir(tmp_path)
    state_dir = tmp_path / ".metaensemble" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "department.db").write_bytes(b"placeholder")

    def fake_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqlite3, "connect", fake_connect)
    result = check_project_state()
    assert result.status == "WARN"
    assert "permission" in result.detail.lower()
    assert "corruption" in result.detail.lower()


def _stage_unopenable_project_under(parent: Path, monkeypatch) -> None:
    """Helper: create a project at `parent` whose Ledger DB raises
    `unable to open database file` on connect. The caller is responsible
    for monkeypatching `Path.home` and `sys.platform` as needed."""
    import sqlite3

    state_dir = parent / ".metaensemble" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "department.db").write_bytes(b"placeholder")
    monkeypatch.chdir(parent)

    def fake_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqlite3, "connect", fake_connect)


def test_check_project_state_open_failure_under_desktop_names_icloud(tmp_path, monkeypatch):
    """When the project sits under ~/Desktop on macOS and SQLite fails to
    open the DB, C4's remediation must name iCloud as a likely cause."""
    import metaensemble.lib.doctor as doctor_mod

    fake_home = tmp_path
    project = fake_home / "Desktop" / "proj"
    project.mkdir(parents=True)
    _stage_unopenable_project_under(project, monkeypatch)

    monkeypatch.setattr(doctor_mod.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")

    result = check_project_state()
    assert result.status == "WARN"
    assert "icloud" in result.remediation.lower()
    assert "desktop" in result.remediation.lower()


def test_check_project_state_open_failure_outside_icloud_default_omits_hint(
    tmp_path, monkeypatch
):
    """The iCloud hint must NOT appear when the project is outside the
    Desktop/Documents default-sync roots — that would be a misleading
    remediation."""
    import metaensemble.lib.doctor as doctor_mod

    fake_home = tmp_path
    project = fake_home / "code" / "proj"
    project.mkdir(parents=True)
    _stage_unopenable_project_under(project, monkeypatch)

    monkeypatch.setattr(doctor_mod.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")

    result = check_project_state()
    assert result.status == "WARN"
    assert "icloud" not in result.remediation.lower()


def test_check_window_capacity_labels_source_and_cwd(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.chdir(tmp_path)
    state = home / ".metaensemble" / "state"
    state.mkdir(parents=True)
    native_path = state / "runtime-rate-limits.json"
    from metaensemble.lib import native_state
    monkeypatch.setattr(native_state, "_DEFAULT_PATH", native_path)
    captured_at = datetime.now(timezone.utc).isoformat()
    reset_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    native_path.write_text(json.dumps({
        "captured_at": captured_at,
        "rate_limits": {
            "five_hour_window": {
                "used_percentage": 10.0,
                "resets_at": reset_at,
            },
        },
    }))

    result = check_window_capacity_calibrated()

    assert result.status == "OK"
    assert "source:" in result.detail
    assert "cwd:" in result.detail


# --- C5: hook error log --------------------------------------------------


def test_check_hook_log_missing_returns_ok(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = check_hook_log()
    assert result.status == "OK"
    assert "No hook errors" in result.detail


def test_check_hook_log_empty_returns_ok(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("")
    result = check_hook_log()
    assert result.status == "OK"


def test_check_hook_log_with_few_entries_returns_ok(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        json.dumps({"ts": "2026-05-15T00:00:00Z", "kind": "manifest-validation-failed",
                    "message": "bad yaml", "context": {}}) + "\n"
    )
    result = check_hook_log()
    assert result.status == "OK"
    assert "manifest-validation-failed" in result.detail


def test_check_hook_log_recent_burst_returns_warn(tmp_path, monkeypatch):
    """C5 escalates to WARN on recurrence inside the recency window."""
    from datetime import datetime, timezone

    monkeypatch.chdir(tmp_path)
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    lines = [
        json.dumps({"ts": f"2026-07-0{i}T12:00:00+00:00",
                    "kind": "manifest-validation-failed",
                    "message": "x", "context": {}})
        for i in range(1, 4)
    ]
    log_path.write_text("\n".join(lines) + "\n")
    result = check_hook_log(now=datetime(2026, 7, 3, 13, tzinfo=timezone.utc))
    assert result.status == "WARN"


def test_check_hook_log_unparseable_timestamps_count_as_recent(tmp_path, monkeypatch):
    """Entries whose ts cannot be parsed fail toward attention, not silence."""
    monkeypatch.chdir(tmp_path)
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    lines = [
        json.dumps({"ts": f"t{i}", "kind": "manifest-validation-failed",
                    "message": "x", "context": {}})
        for i in range(15)
    ]
    log_path.write_text("\n".join(lines) + "\n")
    result = check_hook_log()
    assert result.status == "WARN"


def test_check_hook_log_historical_noise_stays_ok(tmp_path, monkeypatch):
    """Live-test regression (2026-07-03): an append-only log full of
    since-fixed historical errors (e.g. pre-isolation test leakage) must
    not keep C5 in WARN forever. Only recurrence inside the recency
    window warns."""
    from datetime import datetime, timezone

    monkeypatch.chdir(tmp_path)
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    lines = [
        json.dumps({"ts": "2026-06-20T21:00:00+00:00",
                    "kind": "reconcile-sidecar-failed",
                    "message": "FOREIGN KEY constraint failed",
                    "context": {"run_id": "run-001"}})
        for _ in range(30)
    ]
    log_path.write_text("\n".join(lines) + "\n")
    result = check_hook_log(now=datetime(2026, 7, 3, 13, tzinfo=timezone.utc))
    assert result.status == "OK"
    assert "30 lifetime" in result.detail


# --- C10: Ledger recording health ---------------------------------------


def _seed_project_ledger(project: Path):
    from metaensemble.lib.ledger import Executor, Ledger

    state = project / ".metaensemble" / "state"
    state.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(db_path=state / "department.db", jsonl_path=state / "runs.jsonl")
    migration = (
        REPO_ROOT / "metaensemble" / "state" / "migrations" / "001_init.sql"
    ).read_text()
    ledger.initialize(migration)
    ledger.ensure_role(
        role_id="backend",
        version="1.0.0",
        spec_path="roles/backend.md",
        model_tier="sonnet",
    )
    executor = Executor(
        executor_id="exec-1",
        alias="be-001",
        role_id="backend",
        parent_executor_id=None,
        created_ts=datetime.now(timezone.utc).isoformat(),
        last_seen_ts=datetime.now(timezone.utc).isoformat(),
        status="active",
    )
    ledger.upsert_executor(executor)
    ledger.ensure_task(task_id="task-1", task_type="test", status="open")
    return ledger


def test_c10_fails_on_unmatched_post_task_failed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ledger = _seed_project_ledger(tmp_path)
    ledger.close()
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": "post-task-failed",
            "message": "Error binding parameter 4: type 'dict' is not supported",
            "context": {"run_id": "run-missing"},
        }) + "\n"
    )

    result = check_ledger_recording_health()

    assert result.status == "FAIL"
    assert "run-missing" in result.detail
    assert "recording_failed" in result.detail


def test_c10_suppresses_matched_recording_failed_history(tmp_path, monkeypatch):
    from metaensemble.lib.ledger import Run

    monkeypatch.chdir(tmp_path)
    ledger = _seed_project_ledger(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    ledger.append_run(Run(
        run_id="run-explained",
        executor_id="exec-1",
        task_id="task-1",
        model="sonnet",
        tokens_in=100,
        tokens_out=0,
        window_id="2026-05-27T05",
        started_ts=now,
        ended_ts=now,
        outcome="recording_failed",
        failure_reason="post-task recording failed: bind error",
    ))
    ledger.close()
    log_path = tmp_path / ".metaensemble" / "hooks" / "log.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        json.dumps({
            "ts": now,
            "kind": "post-task-failed",
            "message": "bind error",
            "context": {"run_id": "run-explained"},
        }) + "\n"
    )

    result = check_ledger_recording_health()

    assert result.status == "OK"
    assert "Matched recording_failed log pairs: 1" in result.detail


# --- Integration: CLI exit code ------------------------------------------


def test_cli_doctor_exit_code_with_failures(tmp_path, monkeypatch):
    """The CLI returns non-zero when at least one check fails."""
    # Create a tmp project with a corrupted DB so C4 fails.
    state_dir = tmp_path / ".metaensemble" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "department.db").write_bytes(b"not a sqlite file")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    # Point HOME at the tmp_path so the launcher-presence check doesn't pick up
    # a real launcher on the developer's machine and downgrade the .pth state
    # away from FAIL.
    env["HOME"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "metaensemble.cli", "doctor"],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
    )
    assert proc.returncode != 0
    assert "[FAIL]" in proc.stdout
    assert "C4" in proc.stdout


def test_cli_doctor_renders_markdown_header(tmp_path):
    """Doctor output starts with the canonical Markdown header."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "metaensemble.cli", "doctor"],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
    )
    assert proc.stdout.startswith("## MetaEnsemble doctor")


# --- C6: venv entry-point script -----------------------------------------


def test_check_venv_entry_point_skipped_after_wheel_installs():
    """C6 returns SKIP regardless of state.

    The old check looked for the resilient launcher rendered by
    bootstrap.sh into the venv's `metaensemble` script. The bootstrap
    script and the launcher template are gone; the wheel install's
    entry point is correct by construction.
    """
    from metaensemble.lib import doctor

    result = doctor.check_venv_entry_point()
    assert result.check_id == "C6"
    assert result.status == "SKIP"
    assert "deprecated" in result.detail.lower()


def test_render_report_includes_each_check():
    """The renderer should include a section per check and a final status line."""
    report = run_doctor()
    text = render_report(report)
    for cid in ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"):
        assert cid in text
    assert "Status:" in text


# --- C9: runtime vendored -------------------------------------------------


def test_doctor_c1_c6_deprecated_c9_active(tmp_path, monkeypatch):
    """C1 and C6 must return SKIP; C9 must
    actively verify the vendored runtime (symlink + MANIFEST + runner)."""
    from metaensemble.lib import doctor as _doctor
    from metaensemble.lib.installer import _vendor_runtime_atomically

    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    # Pre-condition: with no runtime vendored, C9 WARNs.
    result = _doctor.check_runtime_vendored()
    assert result.check_id == "C9"
    assert result.status == "WARN"

    # Vendor it.
    _vendor_runtime_atomically(home=home)

    # Now C9 is OK; C1 and C6 stay SKIP.
    result = _doctor.check_runtime_vendored()
    assert result.status == "OK"
    assert "MANIFEST verified" in result.detail
    assert _doctor.check_pth_files().status == "SKIP"
    assert _doctor.check_venv_entry_point().status == "SKIP"


# --- C13: pending sidecar hygiene ------------------------------------------


def _write_pending_sidecar(project: Path, run_id: str, started_ts: str) -> Path:
    pending = project / ".metaensemble" / "state" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "started_ts": started_ts}))
    return path


def test_c13_quarantined_sidecar_returns_warn(tmp_path, monkeypatch):
    """A quarantined sidecar must surface its run_id and point at the
    inspect-then-delete-or-restore remediation."""
    monkeypatch.chdir(tmp_path)
    quarantine = tmp_path / ".metaensemble" / "state" / "pending" / "quarantine"
    quarantine.mkdir(parents=True)
    (quarantine / "run-quarantined.json").write_text(
        json.dumps({"run_id": "run-quarantined"})
    )

    result = check_pending_sidecar_hygiene()

    assert result.check_id == "C13"
    assert result.status == "WARN"
    assert "run-quarantined" in result.detail
    assert "metaensemble reconcile" in result.remediation


def test_c13_quarantine_listing_is_bounded(tmp_path, monkeypatch):
    """The detail lists at most 5 run_ids plus the total count, so a
    directory full of residue cannot flood the report."""
    monkeypatch.chdir(tmp_path)
    quarantine = tmp_path / ".metaensemble" / "state" / "pending" / "quarantine"
    quarantine.mkdir(parents=True)
    for i in range(7):
        (quarantine / f"run-q{i}.json").write_text("{}")

    result = check_pending_sidecar_hygiene()

    assert result.status == "WARN"
    assert "7 quarantined" in result.detail
    assert "run-q4" in result.detail
    assert "run-q6" not in result.detail
    assert "2 more" in result.detail


def test_c13_stale_pending_sidecar_returns_warn(tmp_path, monkeypatch):
    """A pending sidecar whose started_ts is 2 days old should have been
    swept by the session-start reconcile; its survival is a WARN."""
    from datetime import timedelta

    monkeypatch.chdir(tmp_path)
    started = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    _write_pending_sidecar(tmp_path, "run-stale", started)

    result = check_pending_sidecar_hygiene()

    assert result.status == "WARN"
    assert "run-stale" in result.detail
    assert "metaensemble reconcile" in result.remediation


def test_c13_fresh_pending_sidecar_returns_ok(tmp_path, monkeypatch):
    """A fresh pending sidecar is normal in-flight state, not a problem."""
    monkeypatch.chdir(tmp_path)
    _write_pending_sidecar(
        tmp_path, "run-fresh", datetime.now(timezone.utc).isoformat()
    )

    result = check_pending_sidecar_hygiene()

    assert result.status == "OK"


def test_c13_absent_directories_return_ok(tmp_path, monkeypatch):
    """No pending/ or quarantine/ directory at all is a healthy state."""
    monkeypatch.chdir(tmp_path)

    result = check_pending_sidecar_hygiene()

    assert result.status == "OK"


def test_c13_corrupt_pending_sidecar_warns_without_crash(tmp_path, monkeypatch):
    """A sidecar that fails to parse counts toward the WARN with a
    parse-failure note — reconcile skips it silently, so doctor is the
    only surface that can flag it."""
    monkeypatch.chdir(tmp_path)
    pending = tmp_path / ".metaensemble" / "state" / "pending"
    pending.mkdir(parents=True)
    (pending / "run-corrupt.json").write_text("{not json")

    result = check_pending_sidecar_hygiene()

    assert result.status == "WARN"
    assert "parse" in result.detail.lower()
    assert "run-corrupt" in result.detail


def test_c13_registered_in_run_doctor(tmp_path, monkeypatch):
    """C13 must appear in the doctor's check registry and rendered output."""
    monkeypatch.chdir(tmp_path)

    report = run_doctor()

    assert any(r.check_id == "C13" for r in report.results)
    assert "C13" in render_report(report)


# --- The project the checks look at, and its adoption ----------------------


def _init_project(folder: Path) -> Path:
    """A project adopted with this version, by the command that does it."""
    folder.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    subprocess.run(
        [sys.executable, "-m", "metaensemble.cli", "init"],
        capture_output=True, text=True, env=env, cwd=str(folder), check=True,
    )
    return folder


def test_c4_from_a_subfolder_looks_at_the_project(tmp_path, monkeypatch):
    """The checks answer for the project, wherever in it they are run from."""
    project = _init_project(tmp_path / "proj")
    sub = project / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)

    result = check_project_state()

    assert result.status == "OK"
    assert str(project / ".metaensemble" / "state") in result.detail
    assert "Adopted " in result.detail
    assert not (sub / ".metaensemble").exists()


def test_c4_points_a_project_from_an_earlier_version_at_migrate(tmp_path, monkeypatch):
    from metaensemble.tests.test_migration import _legacy_project

    project = _legacy_project(tmp_path)
    monkeypatch.chdir(project)

    result = check_project_state()

    assert result.status == "WARN"
    assert "adopted by an earlier version" in result.detail
    assert "metaensemble migrate" in result.remediation
    report = render_report(run_doctor())
    assert "Run `metaensemble migrate` from your project root" in report


def test_c4_a_state_folder_alone_is_not_a_project(tmp_path, monkeypatch):
    from metaensemble.tests.test_migration import _legacy_ledger

    _legacy_ledger(tmp_path / ".metaensemble" / "state" / "department.db")
    monkeypatch.chdir(tmp_path)

    result = check_project_state()

    assert result.status == "WARN"
    assert "no adoption record" in result.detail


def test_c2_names_the_registrations_this_version_adds(monkeypatch, tmp_path):
    """Settings written by an earlier version lack hooks this one registers."""
    from metaensemble.lib import doctor
    from metaensemble.lib.installer import _metaensemble_hook_entries

    entries = _metaensemble_hook_entries()
    for event in ("SessionEnd", "SubagentStart", "PostToolUseFailure"):
        entries.pop(event)
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"hooks": entries}))
    monkeypatch.setattr(doctor, "_claude_settings_path", lambda: settings_path)

    result = doctor.check_hook_wiring()

    assert result.status == "WARN"
    assert "SessionEnd → session_end.py" in result.detail
    assert "SubagentStart → subagent_start.py" in result.detail
    assert "metaensemble user-setup" in result.remediation

    settings_path.write_text(json.dumps({"hooks": _metaensemble_hook_entries()}))
    assert doctor.check_hook_wiring().status == "OK"


# --- C10: Runs closed without evidence --------------------------------------


def test_c10_warns_on_runs_closed_with_nothing_showing_how(tmp_path, monkeypatch):
    from metaensemble.lib.ledger import Run

    monkeypatch.chdir(tmp_path)
    ledger = _seed_project_ledger(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    common = dict(executor_id="exec-1", task_id="task-1", model="sonnet", tokens_in=1, tokens_out=0,
                  window_id="w", started_ts=now, ended_ts=now)
    # Seen to end with its session: an observed end, and not a recording problem.
    ledger.append_run(Run(run_id="run-seen", outcome="interrupted", end_evidence="session_end", **common))
    ledger.close()
    assert check_ledger_recording_health().status == "OK"

    ledger = _seed_project_ledger(tmp_path)
    ledger.append_run(Run(run_id="run-unseen", outcome="unknown", end_evidence="not_listed",
                          failure_reason="the runtime no longer lists the Run and no stop was observed",
                          **common))
    ledger.close()

    result = check_ledger_recording_health()

    assert result.status == "WARN"
    assert "run-unseen" in result.detail and "run-seen" not in result.detail


# --- C14: state outside adopted projects -------------------------------------


def test_c14_lists_strays_and_unmigrated_projects_and_changes_nothing(tmp_path, monkeypatch):
    import hashlib

    from metaensemble.lib import doctor
    from metaensemble.tests.test_migration import LEGACY_RUNS, _legacy_ledger, _legacy_project

    project = _init_project(tmp_path / "workspace" / "proj")
    stray = project / "app"
    _legacy_ledger(stray / ".metaensemble" / "state" / "department.db", runs=LEGACY_RUNS[:2])
    (tmp_path / "workspace" / ".metaensemble" / "state").mkdir(parents=True)
    unmigrated = _legacy_project(project / "vendor", name="tool")

    def files(folder: Path) -> dict[str, str]:
        return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(folder.rglob("*")) if p.is_file()}

    before = {folder: files(folder) for folder in (stray, tmp_path / "workspace" / ".metaensemble", unmigrated)}
    monkeypatch.chdir(project / "app")   # a subfolder: the answer is the project's

    result = doctor.check_state_outside_projects()

    assert result.check_id == "C14" and result.status == "WARN"
    assert "2 state folder(s)" in result.detail
    assert f"{stray.resolve()} (inside this project; holds 2 Run(s))" in result.detail
    assert "above this project; holds no Runs" in result.detail
    assert "1 other project(s) adopted by an earlier version" in result.detail
    assert "Nothing listed here is changed automatically." in result.remediation
    assert {folder: files(folder) for folder in before} == before


def test_c14_is_ok_with_nothing_to_report(tmp_path, monkeypatch):
    from metaensemble.lib import doctor

    project = _init_project(tmp_path / "proj")
    monkeypatch.chdir(project)
    assert doctor.check_state_outside_projects().status == "OK"

    elsewhere = tmp_path / "not-a-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert doctor.check_state_outside_projects().status == "OK"
    assert list(elsewhere.iterdir()) == []


# --- C15: the launcher --------------------------------------------------------


def test_c15_launcher_isolation(isolated_home):
    from metaensemble.lib import doctor
    from metaensemble.lib.installer import _runner_text

    assert doctor.check_launcher_isolation().status == "SKIP"

    runner = isolated_home / ".metaensemble" / "runtime" / "bin" / "me-run"
    runner.parent.mkdir(parents=True)
    runner.write_text('#!/bin/sh\nexec /usr/bin/python3 -m metaensemble.cli "$@"\n')
    old = doctor.check_launcher_isolation()
    assert old.status == "WARN" and "metaensemble user-setup" in old.remediation

    runner.write_text(_runner_text("/usr/bin/python3"))
    assert doctor.check_launcher_isolation().status == "OK"


# --- C16: markers from earlier versions ---------------------------------------


def test_c16_fix_removes_only_markers_that_are_dead(tmp_path, isolated_home):
    from metaensemble.lib import doctor
    from metaensemble.tests.test_migration import _legacy_project

    assert doctor.check_leftover_markers().status == "OK"

    on_this_version = _init_project(tmp_path / "current")
    on_an_earlier_one = _legacy_project(tmp_path, name="earlier")
    markers = isolated_home / ".metaensemble" / "state" / "active-dispatches"
    markers.mkdir(parents=True)
    (markers / "gone.json").write_text(json.dumps({"project_root": str(tmp_path / "deleted")}))
    (markers / "current.json").write_text(json.dumps({"project_root": str(on_this_version)}))
    (markers / "earlier.json").write_text(json.dumps({"project_root": str(on_an_earlier_one)}))

    found = doctor.check_leftover_markers()
    assert found.status == "WARN" and "3 dispatch marker(s)" in found.detail
    assert "1 point at a project still on an earlier version" in found.detail
    assert sorted(p.name for p in markers.iterdir()) == ["current.json", "earlier.json", "gone.json"]

    fixed = doctor.check_leftover_markers(fix=True)
    assert "Removed 2 dispatch marker(s)" in fixed.detail and fixed.status == "WARN"
    assert sorted(p.name for p in markers.iterdir()) == ["earlier.json"]


# --- C17: the runtime version ---------------------------------------------------


def test_c17_reads_the_runtime_version_from_recorded_runs(tmp_path, monkeypatch):
    from metaensemble.lib import doctor
    from metaensemble.lib.compat import TESTED_RUNTIME_VERSIONS
    from metaensemble.lib.ledger import Run

    monkeypatch.chdir(tmp_path)
    assert doctor.check_runtime_version().status == "OK"            # nothing to read

    def record(run_id: str, version: str, minute: int) -> None:
        ledger = _seed_project_ledger(tmp_path)
        stamp = f"2026-12-02T10:{minute:02d}:00+00:00"
        ledger.append_run(Run(
            run_id=run_id, executor_id="exec-1", task_id="task-1", model="sonnet", tokens_in=1,
            tokens_out=1, window_id="w", started_ts=stamp, ended_ts=stamp, outcome="ok",
            runtime_version=version,
        ))
        ledger.close()

    tested = TESTED_RUNTIME_VERSIONS[0]
    record("run-1", tested, 1)
    result = doctor.check_runtime_version()
    assert result.status == "OK" and "produced the most recent Run here" in result.detail

    major, minor, patch = tested.split(".")
    record("run-2", f"{major}.{minor}.{int(patch) + 9}", 2)
    result = doctor.check_runtime_version()
    assert result.status == "OK" and "was not tested" in result.detail and "`unknown`" in result.detail

    record("run-3", f"{int(major) + 1}.0.0", 3)
    result = doctor.check_runtime_version()
    assert result.status == "WARN" and "different release line" in result.detail


def test_every_check_is_registered(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ids = [r.check_id for r in run_doctor().results]
    assert ids == [f"C{n}" for n in range(1, 18)]


def test_c4_names_an_adoption_record_from_elsewhere(tmp_path, monkeypatch):
    project = tmp_path / "cloned"
    meta = project / ".metaensemble"
    _init_project(project)
    record = json.loads((meta / "adoption.json").read_text())
    record["adoption_id"] = "made-somewhere-else"
    (meta / "adoption.json").write_text(json.dumps(record))
    monkeypatch.chdir(project)

    result = check_project_state()

    assert result.status == "WARN"
    assert "was not made on this machine" in result.detail
    assert "metaensemble adopt" in result.remediation and "quality.yaml" in result.remediation
