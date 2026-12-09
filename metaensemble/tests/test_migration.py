"""Snapshots, restores, and moving a project from an earlier release.

The Ledgers these tests start from are built in the shape release 0.3.0 left
on disk, so a migration here does what it will do to a real project: rebuild
`runs` to admit the `unknown` outcome and add the columns that release did
not have.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from metaensemble import cli
from metaensemble.lib import migration as M
from metaensemble.lib.ledger import Ledger, Run, canonical_migration_sql
from metaensemble.lib.project import has_legacy_adoption, is_adopted

# The tables as release 0.3.0 created them.
LEGACY_SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE roles (
  role_id    TEXT PRIMARY KEY,
  version    TEXT NOT NULL,
  spec_path  TEXT NOT NULL,
  model_tier TEXT NOT NULL CHECK (model_tier IN ('opus', 'sonnet', 'haiku')),
  created_ts TEXT NOT NULL
);
CREATE TABLE executors (
  executor_id        TEXT PRIMARY KEY,
  alias              TEXT NOT NULL UNIQUE,
  role_id            TEXT NOT NULL REFERENCES roles(role_id),
  parent_executor_id TEXT REFERENCES executors(executor_id),
  created_ts         TEXT NOT NULL,
  last_seen_ts       TEXT NOT NULL,
  status             TEXT NOT NULL CHECK (status IN ('idle', 'active', 'retired'))
);
CREATE TABLE tasks (
  task_id        TEXT PRIMARY KEY,
  task_type      TEXT NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'done', 'failed')),
  manifest_path  TEXT,
  parent_task_id TEXT REFERENCES tasks(task_id),
  created_ts     TEXT NOT NULL
);
CREATE TABLE runs (
  run_id           TEXT PRIMARY KEY,
  executor_id      TEXT NOT NULL REFERENCES executors(executor_id),
  task_id          TEXT NOT NULL REFERENCES tasks(task_id),
  model            TEXT NOT NULL,
  tokens_in        INTEGER NOT NULL,
  tokens_out       INTEGER NOT NULL,
  window_id        TEXT NOT NULL,
  started_ts       TEXT NOT NULL,
  ended_ts         TEXT NOT NULL,
  outcome          TEXT NOT NULL CHECK (outcome IN (
                     'ok', 'failed', 'partial',
                     'interrupted', 'budget_exceeded', 'recording_failed'
                   )),
  brief_in_path         TEXT,
  brief_out_path        TEXT,
  deliverable_path      TEXT,
  failure_reason        TEXT,
  quality_state         TEXT,
  quality_findings_json TEXT
);
CREATE INDEX idx_runs_window         ON runs(window_id);
CREATE INDEX idx_runs_executor       ON runs(executor_id);
CREATE INDEX idx_runs_task           ON runs(task_id);
CREATE INDEX idx_runs_ended_ts       ON runs(ended_ts);
CREATE INDEX idx_executors_alias     ON executors(alias);
CREATE INDEX idx_executors_last_seen ON executors(last_seen_ts);
CREATE INDEX idx_executors_role      ON executors(role_id);
CREATE INDEX idx_tasks_status        ON tasks(status);
CREATE INDEX idx_tasks_parent        ON tasks(parent_task_id);
ALTER TABLE runs ADD COLUMN role_version TEXT;
ALTER TABLE runs ADD COLUMN requested_model_tier TEXT;
ALTER TABLE runs ADD COLUMN model_source TEXT;
ALTER TABLE runs ADD COLUMN deliverable_ref_json TEXT;
ALTER TABLE runs ADD COLUMN files_touched_json TEXT;
ALTER TABLE runs ADD COLUMN tool_use_json TEXT;
ALTER TABLE runs ADD COLUMN review_findings_json TEXT;
ALTER TABLE runs ADD COLUMN cache_read_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN cache_create_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN orchestration_tokens INTEGER NOT NULL DEFAULT 0;
"""

LEGACY_RUNS = [
    # run_id, executor, task, outcome, tokens_in, tokens_out, failure_reason, files_touched_json
    ("run-a1", "exec-1", "task-1", "ok", 1200, 340, None, '["src/app.py"]'),
    ("run-a2", "exec-1", "task-1", "interrupted", 90, 0, None, None),
    ("run-a3", "exec-2", "task-2", "failed", 5_000_000_000, 12, "the reviewer said « no »", None),
    ("run-a4", "exec-2", "task-2", "partial", 77, 5, None, "[]"),
    ("run-a5", "exec-1", "task-2", "recording_failed", 0, 0, "post-task write failed", None),
    ("run-a6", "exec-2", "task-1", "budget_exceeded", 10, 1, None, None),
]


class Interrupted(BaseException):
    """Stands in for a process that is killed: nothing catches it."""


def _legacy_ledger(db: Path, runs=LEGACY_RUNS) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO roles VALUES (?, '1.0.0', ?, 'sonnet', '2026-07-01T00:00:00+00:00')",
            [("backend", "roles/backend.md"), ("reviewer", "roles/reviewer.md")],
        )
        conn.executemany(
            "INSERT INTO executors VALUES (?, ?, ?, NULL, '2026-07-01T00:00:00+00:00', "
            "'2026-07-09T00:00:00+00:00', 'active')",
            [("exec-1", "be-1a2", "backend"), ("exec-2", "rev-9z8", "reviewer")],
        )
        conn.executemany(
            "INSERT INTO tasks VALUES (?, 'feature', 'in_progress', NULL, NULL, '2026-07-01T00:00:00+00:00')",
            [("task-1",), ("task-2",)],
        )
        for index, (run_id, executor, task, outcome, t_in, t_out, reason, files) in enumerate(runs):
            conn.execute(
                "INSERT INTO runs (run_id, executor_id, task_id, model, tokens_in, tokens_out, window_id, "
                "started_ts, ended_ts, outcome, failure_reason, files_touched_json, role_version) "
                "VALUES (?, ?, ?, 'sonnet', ?, ?, '2026-07-02T05', ?, ?, ?, ?, ?, '1.0.0')",
                (run_id, executor, task, t_in, t_out,
                 f"2026-07-0{index + 1}T10:00:00+00:00", f"2026-07-0{index + 1}T10:05:00+00:00",
                 outcome, reason, files),
            )


def _legacy_project(base: Path, name: str = "proj") -> Path:
    """A project as release 0.3.0 left it: adopted, and with no adoption record."""
    project = base / name
    meta = project / ".metaensemble"
    state = meta / "state"
    _legacy_ledger(state / "department.db")
    (meta / "install-decisions.yaml").write_text("agents: {}\n")
    (meta / "budgets.yaml").write_text("window_capacity_tokens: 1000000\n")
    (state / "runs.jsonl").write_text('{"run_id": "run-a1"}\n{"run_id": "run-a2"}\n')
    (state / "pending").mkdir()
    (state / "pending" / "run-p1.json").write_text(json.dumps({
        "run_id": "run-p1", "session_id": "sess-old", "executor_id": "exec-1", "task_id": "task-1",
        "role_id": "backend", "model_tier": "sonnet", "started_ts": "2026-07-08T10:00:00+00:00",
        "window_id": "2026-07-08T10", "estimated_tokens_in": 10,
    }))
    return project


def _db(project: Path) -> Path:
    return project / ".metaensemble" / "state" / "department.db"


def _tree(project: Path) -> dict[str, str]:
    """Every file under the project's `.metaensemble`, by content.

    The Ledger is compared by what it holds. SQLite's `-wal` and `-shm` side
    files come and go with any reader and are left out.
    """
    out: dict[str, str] = {}
    meta = project / ".metaensemble"
    for path in sorted(meta.rglob("*")):
        if not path.is_file() or path.name.endswith(("-wal", "-shm")):
            continue
        key = path.relative_to(meta).as_posix()
        if path.name == "department.db":
            digest = M.read_digest(path)
            out[key] = json.dumps(digest.to_json(), sort_keys=True)
        else:
            out[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _ids(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute("SELECT run_id FROM runs ORDER BY run_id")]


def _new_run(run_id: str) -> Run:
    return Run(
        run_id=run_id, executor_id="exec-1", task_id="task-1", model="sonnet",
        tokens_in=5, tokens_out=6, window_id="2026-12-02T10",
        started_ts="2026-12-02T10:00:00+00:00", ended_ts="2026-12-02T10:01:00+00:00",
        outcome="unknown", writer_version="0.4.0",
    )


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A home directory of the test's own, and no project named in the environment."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.delenv("METAENSEMBLE_STATE_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    return folder


# --- Snapshots ---------------------------------------------------------------


def test_snapshot_keeps_rows_still_in_the_write_ahead_log(tmp_path, home):
    """A committed Run can sit in the log and not yet in the main file. A copy
    of the main file loses it. The snapshot does not."""
    project = _legacy_project(tmp_path)
    db = _db(project)
    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute(
            "INSERT INTO runs (run_id, executor_id, task_id, model, tokens_in, tokens_out, window_id, "
            "started_ts, ended_ts, outcome) VALUES ('run-in-the-log', 'exec-1', 'task-1', 'sonnet', 1, 1, "
            "'w', '2026-07-09T00:00:00+00:00', '2026-07-09T00:01:00+00:00', 'ok')"
        )
        plain = tmp_path / "plain-copy.db"
        shutil.copy2(db, plain)
        snapshot = M.take_snapshot(db.parent)
    finally:
        writer.close()

    assert "run-in-the-log" not in _ids(plain), "the control: a copy of the main file alone misses it"
    assert "run-in-the-log" in _ids(snapshot.db_path)
    assert snapshot.runs == len(LEGACY_RUNS) + 1


def test_snapshot_is_one_checked_file(tmp_path, home):
    project = _legacy_project(tmp_path)
    snapshot = M.take_snapshot(_db(project).parent)

    assert sorted(p.name for p in snapshot.path.iterdir()) == ["department.db", "pending", "snapshot.json"]
    with closing(sqlite3.connect(snapshot.db_path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert snapshot.restore_proved is True
    assert {name: table.rows for name, table in snapshot.digest.tables.items()} == {
        "executors": 2, "roles": 2, "runs": len(LEGACY_RUNS), "tasks": 2,
    }
    assert list(snapshot.pending) == ["run-p1.json"]
    assert M.verify_snapshot(snapshot.path).digest == snapshot.digest
    assert not list(snapshot.path.parent.glob("*" + M.PARTIAL_SUFFIX))


def test_backup_restores_every_table(tmp_path, home):
    project = _legacy_project(tmp_path)
    db = _db(project)
    before = M.read_digest(db)
    snapshot = M.take_snapshot(db.parent)

    # Every table changes after the snapshot.
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("DELETE FROM runs WHERE run_id = 'run-a3'")
        conn.execute("UPDATE runs SET outcome = 'failed' WHERE run_id = 'run-a1'")
        conn.execute("INSERT INTO roles VALUES ('qa', '1.0.0', 'roles/qa.md', 'haiku', '2026-08-01T00:00:00+00:00')")
        conn.execute("UPDATE executors SET status = 'retired' WHERE executor_id = 'exec-2'")
        conn.execute("UPDATE tasks SET status = 'done' WHERE task_id = 'task-1'")
        conn.execute(
            "INSERT INTO runs (run_id, executor_id, task_id, model, tokens_in, tokens_out, window_id, "
            "started_ts, ended_ts, outcome) VALUES ('run-later', 'exec-1', 'task-1', 'sonnet', 1, 1, 'w', "
            "'2026-08-02T00:00:00+00:00', '2026-08-02T00:01:00+00:00', 'ok')"
        )
    assert before.differences(M.read_digest(db))

    result = M.restore_snapshot(db.parent, snapshot.path)

    assert before.differences(M.read_digest(db)) == [], "every table is back, rows and definitions"
    assert result.runs_restored == len(LEGACY_RUNS)
    assert result.runs_set_aside == ("run-later",)
    # What was there is kept, and holds the Run the restore set aside.
    assert result.kept_before is not None and not result.kept_before_is_raw
    assert "run-later" in _ids(result.kept_before / "department.db")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a_snapshot_that_changed_is_not_restored(tmp_path, home):
    project = _legacy_project(tmp_path)
    db = _db(project)
    snapshot = M.take_snapshot(db.parent)
    with closing(sqlite3.connect(snapshot.db_path, isolation_level=None)) as conn:
        conn.execute("DELETE FROM runs WHERE run_id = 'run-a1'")
    before = _tree(project)

    with pytest.raises(M.SnapshotError, match="changed since the snapshot was taken"):
        M.restore_snapshot(db.parent, snapshot.path)
    assert _tree(project) == before, "a refused restore changes nothing"


def test_a_snapshot_that_fails_its_checks_is_never_left_behind(tmp_path, home, monkeypatch):
    project = _legacy_project(tmp_path)

    def refuse(*_args, **_kwargs):
        raise M.SnapshotError("did not restore")

    monkeypatch.setattr(M, "_prove_restore", refuse)
    with pytest.raises(M.SnapshotError):
        M.take_snapshot(_db(project).parent)
    root = M.snapshots_root(_db(project).parent)
    assert not root.exists() or list(root.iterdir()) == []


def test_restore_replaces_a_ledger_that_cannot_be_read_and_keeps_a_copy(tmp_path, home):
    project = _legacy_project(tmp_path)
    db = _db(project)
    good = M.read_digest(db)
    snapshot = M.take_snapshot(db.parent)
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    db.write_bytes(b"this is not a database" * 64)

    result = M.restore_snapshot(db.parent, snapshot.path)

    assert good.differences(M.read_digest(db)) == []
    assert result.kept_before_is_raw is True
    assert (result.kept_before / "department.db").read_bytes().startswith(b"this is not a database")
    with pytest.raises(M.SnapshotError, match="cannot be restored"):
        M.load_snapshot(result.kept_before)


def test_restore_keeps_dispatches_in_flight(tmp_path, home):
    """A restore puts back the pending records it holds and removes none."""
    project = _legacy_project(tmp_path)
    state = _db(project).parent
    snapshot = M.take_snapshot(state)
    (state / "pending" / "run-p1.json").unlink()                      # finished since
    (state / "pending" / "run-now.json").write_text('{"run_id": "run-now"}')  # in flight now

    result = M.restore_snapshot(state, snapshot.path)

    assert result.pending_restored == ("run-p1.json",)
    assert sorted(p.name for p in (state / "pending").glob("*.json")) == ["run-now.json", "run-p1.json"]


# --- Migration ---------------------------------------------------------------


def test_migrate_reports_before_it_changes_anything(tmp_path, home, capsys):
    project = _legacy_project(tmp_path)
    before = _tree(project)

    assert cli.main(["migrate", str(project), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "Adopted by an earlier release" in out
    assert f"Ledger: {len(LEGACY_RUNS)} Runs" in out
    assert "recorded before this release: 6" in out
    assert "`runs.outcome` does not admit `unknown`" in out
    assert "Dry run: nothing was changed." in out
    assert _tree(project) == before
    assert not is_adopted(project)


def test_migrate_is_idempotent_and_reversible(tmp_path, home, capsys):
    project = _legacy_project(tmp_path)
    db = _db(project)
    original = M.read_digest(db)
    original_tree = _tree(project)

    # --- Migrate.
    assert cli.main(["migrate", str(project)]) == 0
    assert is_adopted(project) and not has_legacy_adoption(project)
    facts = M.read_ledger_facts(db)
    assert facts.schema_current and facts.runs == len(LEGACY_RUNS) and facts.legacy_runs == len(LEGACY_RUNS)
    # Every value every table held is still there.
    kept = M.read_digest(db, columns=original.columns())
    assert M._restricted(original).differences(kept, compare_schema=False) == []
    inventory = json.loads(M.inventory_path(project).read_text())
    assert inventory["count"] == len(LEGACY_RUNS)
    assert inventory["run_ids"] == [row[0] for row in LEGACY_RUNS]
    assert inventory["provenance"] == {"framework_version": "unknown", "runtime_version": "unknown"}
    assert inventory["by_outcome"]["ok"] == 1
    snapshots = M.list_snapshots(db.parent)
    assert [s.reason for s in snapshots] == ["before-migrate"]
    assert snapshots[0].digest == original and snapshots[0].restore_proved
    # The copy earlier releases wrote is left as it was, and the pending Run too.
    assert _tree(project)["state/runs.jsonl"] == original_tree["state/runs.jsonl"]
    assert _tree(project)["state/pending/run-p1.json"] == original_tree["state/pending/run-p1.json"]
    # The Ledger now takes what this release writes.
    ledger = Ledger(db_path=db)
    ledger.initialize(canonical_migration_sql())
    assert ledger.append_run(_new_run("run-new")) is True
    ledger.close()

    # --- A second run changes nothing.
    migrated_tree = _tree(project)
    capsys.readouterr()
    assert cli.main(["migrate", str(project)]) == 0
    assert "Nothing to do: this project was migrated" in capsys.readouterr().out
    assert _tree(project) == migrated_tree
    assert M.migrate_project(project).changed is False
    assert _tree(project) == migrated_tree

    # --- Roll back.
    assert cli.main(["migrate", str(project), "--rollback"]) == 0
    out = capsys.readouterr().out
    assert "1 Run(s) recorded since the migration are not in the restored Ledger" in out
    assert original.differences(M.read_digest(db)) == [], "tables and rows are as release 0.3.0 left them"
    assert not is_adopted(project) and has_legacy_adoption(project)
    assert not M.inventory_path(project).exists() and not M.journal_path(project).exists()
    kept_copies = [s for s in M.list_snapshots(db.parent) if s.reason == "before-restore"]
    assert len(kept_copies) == 1 and "run-new" in _ids(kept_copies[0].db_path)
    rolled_back = {k: v for k, v in _tree(project).items() if not k.startswith("snapshots/")}
    assert rolled_back == original_tree

    # --- And it can be migrated again.
    assert cli.main(["migrate", str(project)]) == 0
    assert is_adopted(project) and M.read_ledger_facts(db).schema_current


@pytest.mark.parametrize("stop_after", ["snapshot", "schema-applied", "schema", "adoption", "inventory", "markers"])
def test_interrupted_migration_completes_on_the_next_run(tmp_path, home, stop_after):
    project = _legacy_project(tmp_path)
    db = _db(project)
    original = M.read_digest(db)

    def stop(step: str) -> None:
        if step == stop_after:
            raise Interrupted()

    with pytest.raises(Interrupted):
        M.migrate_project(project, after_step=stop)
    assert M.inspect_project(project).action == "resume"

    result = M.migrate_project(project)

    assert result.resumed is True
    assert is_adopted(project) and M.read_ledger_facts(db).schema_current
    kept = M.read_digest(db, columns=original.columns())
    assert M._restricted(original).differences(kept, compare_schema=False) == []
    # One snapshot, the one taken before anything changed.
    snapshots = M.list_snapshots(db.parent)
    assert len(snapshots) == 1 and snapshots[0].digest == original
    assert json.loads(M.inventory_path(project).read_text())["count"] == len(LEGACY_RUNS)
    assert M.inspect_project(project).action == "nothing"
    # And it can still be undone to exactly where it started.
    M.rollback_migration(project)
    assert original.differences(M.read_digest(db)) == []


def test_migration_interrupted_while_snapshotting_starts_the_snapshot_again(tmp_path, home, monkeypatch):
    project = _legacy_project(tmp_path)
    db = _db(project)
    real = M._prove_restore

    def killed(*_args, **_kwargs):
        raise Interrupted()

    monkeypatch.setattr(M, "_prove_restore", killed)
    with pytest.raises(Interrupted):
        M.migrate_project(project)
    assert M.list_snapshots(db.parent) == [] and not is_adopted(project)
    assert M.read_ledger_facts(db).schema_current is False, "nothing was changed"

    monkeypatch.setattr(M, "_prove_restore", real)
    assert M.migrate_project(project).snapshot is not None
    assert len(M.list_snapshots(db.parent)) == 1 and is_adopted(project)


def test_migration_that_cannot_finish_puts_the_snapshot_back(tmp_path, home, monkeypatch):
    project = _legacy_project(tmp_path)
    db = _db(project)
    original = M.read_digest(db)
    real = M._apply_schema

    def breaks_halfway(path: Path) -> None:
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("DELETE FROM runs WHERE run_id = 'run-a2'")
        raise RuntimeError("disk full")

    monkeypatch.setattr(M, "_apply_schema", breaks_halfway)
    with pytest.raises(M.MigrationError, match="The snapshot was put back"):
        M.migrate_project(project)
    assert original.differences(M.read_digest(db)) == []
    assert not is_adopted(project) and not M.inventory_path(project).exists()

    # The next run, with the fault gone, completes from the same snapshot.
    monkeypatch.setattr(M, "_apply_schema", real)
    result = M.migrate_project(project)
    assert result.resumed and is_adopted(project)
    assert len(M.list_snapshots(db.parent)) == 1
    assert _ids(db) == [row[0] for row in LEGACY_RUNS]


def test_migration_that_would_lose_a_run_is_refused_and_undone(tmp_path, home, monkeypatch):
    project = _legacy_project(tmp_path)
    db = _db(project)
    original = M.read_digest(db)
    real = M._apply_schema

    def loses_a_run(path: Path) -> None:
        real(path)
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("UPDATE runs SET tokens_in = tokens_in + 1 WHERE run_id = 'run-a4'")

    monkeypatch.setattr(M, "_apply_schema", loses_a_run)
    with pytest.raises(M.MigrationError, match="does not hold what the snapshot holds"):
        M.migrate_project(project)
    assert original.differences(M.read_digest(db)) == []
    assert not is_adopted(project)


def test_migrate_does_not_touch_what_is_not_a_legacy_project(tmp_path, home):
    # A state folder with nothing that says the folder was adopted.
    stray = tmp_path / "stray"
    _legacy_ledger(stray / ".metaensemble" / "state" / "department.db")
    before = _tree(stray)
    with pytest.raises(M.MigrationError, match="was never adopted"):
        M.migrate_project(stray)
    assert _tree(stray) == before and not is_adopted(stray)

    # A folder with nothing at all.
    bare = tmp_path / "bare"
    bare.mkdir()
    with pytest.raises(M.MigrationError, match="has not adopted MetaEnsemble"):
        M.migrate_project(bare)
    assert list(bare.iterdir()) == []

    # The home directory.
    (home / ".metaensemble" / "state").mkdir(parents=True)
    (home / ".metaensemble" / "install-decisions.yaml").write_text("agents: {}\n")
    with pytest.raises(M.MigrationError, match="home directory cannot be adopted"):
        M.migrate_project(home)
    assert not is_adopted(home)


def test_migrate_removes_only_markers_that_are_dead(tmp_path, home):
    project = _legacy_project(tmp_path)
    other = tmp_path / "other-live-project"
    other.mkdir()
    markers = home / ".metaensemble" / "state" / "active-dispatches"
    markers.mkdir(parents=True)
    (markers / "mine.json").write_text(json.dumps({"project_root": str(project), "run_id": "r"}))
    (markers / "gone.json").write_text(json.dumps({"project_root": str(tmp_path / "deleted")}))
    (markers / "gone-by-state.json").write_text(json.dumps({
        "state_dir": str(tmp_path / "deleted-too" / ".metaensemble" / "state"),
    }))
    (markers / "theirs.json").write_text(json.dumps({"project_root": str(other)}))

    facts = M.read_marker_facts(project)
    assert facts.total == 4 and len(facts.removable) == 3

    result = M.migrate_project(project)

    assert result.markers_removed == 3
    assert sorted(p.name for p in markers.iterdir()) == ["theirs.json"]


def test_migrate_reports_stray_state_and_leaves_it_alone(tmp_path, home, capsys):
    workspace = tmp_path / "workspace"
    project = _legacy_project(workspace)
    inside = project / "app" / "src"
    _legacy_ledger(inside / ".metaensemble" / "state" / "department.db", runs=LEGACY_RUNS[:4])
    (workspace / ".metaensemble" / "state").mkdir(parents=True)          # above, empty
    _legacy_ledger(home / ".metaensemble" / "state" / "department.db", runs=[])  # a Ledger in the user-level folder
    other_legacy = _legacy_project(project / "vendor", name="tool")       # another project of its own

    def files(folder: Path) -> dict[str, str]:
        return {
            p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()
        }

    untouched = {folder: files(folder) for folder in (inside, workspace / ".metaensemble",
                                                       home / ".metaensemble" / "state", other_legacy)}

    nearby = M.find_nearby_state(project)
    found = {stray.path: stray for stray in nearby.strays}
    assert set(found) == {inside.resolve(), workspace.resolve(), home.resolve()}
    assert found[inside.resolve()].runs == 4 and found[inside.resolve()].where == "inside this project"
    assert found[workspace.resolve()].empty and found[workspace.resolve()].where == "above this project"
    assert found[home.resolve()].where == "the home directory"
    assert nearby.legacy_projects == (other_legacy.resolve(),)

    assert cli.main(["migrate", str(project)]) == 0
    out = capsys.readouterr().out
    assert "State folders in places that never adopted the framework: 3" in out
    assert "holds 4 Runs" in out and "Nothing in them is changed or removed." in out
    assert "Other projects adopted by an earlier release: 1" in out

    # Reported, and not one byte of them written, nor a file added beside them.
    for folder, before in untouched.items():
        assert files(folder) == before, folder
    assert not is_adopted(inside) and not is_adopted(workspace) and not is_adopted(other_legacy)
    # The one thing written under the user-level folder is the user's own list of adoptions.
    assert sorted(p.name for p in (home / ".metaensemble").iterdir()) == ["adopted-projects.json", "state"]


def test_a_project_adopted_by_this_release_has_nothing_to_migrate(tmp_path, home, monkeypatch, capsys):
    project = tmp_path / "fresh"
    project.mkdir()
    monkeypatch.chdir(project)
    assert cli.main(["init"]) == 0
    before = _tree(project)
    capsys.readouterr()

    assert cli.main(["migrate"]) == 0

    assert "Nothing to do: this project is adopted and its Ledger is up to date." in capsys.readouterr().out
    assert _tree(project) == before
    assert M.list_snapshots(_db(project).parent) == []


def test_rollback_without_a_migration_is_refused(tmp_path, home):
    project = _legacy_project(tmp_path)
    before = _tree(project)
    with pytest.raises(M.MigrationError, match="no migration to roll back"):
        M.rollback_migration(project)
    assert _tree(project) == before


# --- The commands ---------------------------------------------------------------


def test_backup_and_restore_commands(tmp_path, home, monkeypatch, capsys):
    project = _legacy_project(tmp_path)
    assert cli.main(["migrate", str(project)]) == 0
    db = _db(project)
    # From a subfolder: the commands act on the project the folder belongs to.
    sub = project / "src" / "deep"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    capsys.readouterr()

    assert cli.main(["backup"]) == 0
    out = capsys.readouterr().out
    assert "Snapshot taken:" in out and f"runs {len(LEGACY_RUNS)}" in out
    assert not (sub / ".metaensemble").exists()
    manual = [s for s in M.list_snapshots(db.parent) if s.reason == "manual"]
    assert len(manual) == 1

    ledger = Ledger(db_path=db)
    ledger.initialize(canonical_migration_sql())
    ledger.append_run(_new_run("run-after-backup"))
    ledger.close()

    assert cli.main(["backup", "--list"]) == 0
    listing = capsys.readouterr().out
    assert manual[0].path.name in listing and "before-migrate" in listing

    assert cli.main(["restore", manual[0].path.name, "--dry-run"]) == 0
    assert "Dry run: nothing was changed." in capsys.readouterr().out
    assert "run-after-backup" in _ids(db)

    assert cli.main(["restore", manual[0].path.name]) == 0
    out = capsys.readouterr().out
    assert "1 Run(s) recorded after the snapshot are not in the restored Ledger" in out
    assert "run-after-backup" not in _ids(db)
    assert M.read_ledger_facts(db).schema_current, "restoring a snapshot of this release keeps its tables"


def test_backup_to_another_folder(tmp_path, home, capsys):
    project = _legacy_project(tmp_path)
    assert cli.main(["migrate", str(project)]) == 0
    elsewhere = tmp_path / "offsite"

    assert cli.main(["backup", str(project), "-o", str(elsewhere)]) == 0

    (folder,) = list(elsewhere.iterdir())
    assert M.verify_snapshot(folder).runs == len(LEGACY_RUNS)


def test_snapshot_commands_create_no_state_outside_a_project(tmp_path, home, monkeypatch, capsys):
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)

    assert cli.main(["backup"]) == 2
    assert cli.main(["restore", "anything"]) == 2
    assert "not inside a project that has adopted MetaEnsemble" in capsys.readouterr().err
    assert list(bare.iterdir()) == []


def test_ledger_export_writes_every_run_and_is_not_a_backup(tmp_path, home, monkeypatch, capsys):
    project = _legacy_project(tmp_path)
    assert cli.main(["migrate", str(project)]) == 0
    monkeypatch.chdir(project)
    target = tmp_path / "out" / "runs.jsonl"
    capsys.readouterr()

    assert cli.main(["ledger", "export", "-o", str(target)]) == 0

    assert f"Exported {len(LEGACY_RUNS)} Run(s)" in capsys.readouterr().out
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    assert [row["run_id"] for row in rows] == [row[0] for row in LEGACY_RUNS]
    assert rows[2]["tokens_in"] == 5_000_000_000 and rows[2]["failure_reason"] == "the reviewer said « no »"
    assert rows[0]["writer_version"] is None, "a Run recorded before this release says so by having no writer"

    assert cli.main(["ledger", "export"]) == 0
    assert len(capsys.readouterr().out.strip().splitlines()) == len(LEGACY_RUNS)


def test_commands_in_a_legacy_project_point_at_migrate(tmp_path, home, monkeypatch, capsys):
    project = _legacy_project(tmp_path)
    monkeypatch.chdir(project)
    before = _tree(project)

    assert cli.main(["ledger", "recent"]) == 2

    assert "run `metaensemble migrate`" in capsys.readouterr().err
    assert _tree(project) == before, "a command that needs a project changes nothing in one that is not migrated"


def test_init_force_snapshots_an_older_ledger_first(tmp_path, home, monkeypatch, capsys):
    """A state folder with an older Ledger and no adoption files: `init --force`
    makes it a project, and snapshots the Ledger before bringing it up to date."""
    folder = tmp_path / "older"
    _legacy_ledger(folder / ".metaensemble" / "state" / "department.db")
    original = M.read_digest(_db(folder))
    monkeypatch.chdir(folder)

    assert cli.main(["init", "--force"]) == 0

    assert "Existing Ledger snapshotted before it is brought up to date" in capsys.readouterr().out
    (snapshot,) = M.list_snapshots(_db(folder).parent)
    assert snapshot.reason == "before-upgrade" and snapshot.digest == original
    assert is_adopted(folder) and M.read_ledger_facts(_db(folder)).schema_current


def test_adopt_migrates_a_project_from_an_earlier_release_first(tmp_path, home, monkeypatch, capsys):
    """Adopting again is the obvious thing to try after an upgrade. It must not
    bring the Ledger up to date as a side effect, with no snapshot."""
    import argparse

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    project = _legacy_project(tmp_path)
    original = M.read_digest(_db(project))
    monkeypatch.chdir(project)
    assert cli.cmd_user_setup(argparse.Namespace(layout="namespaced", dry_run=False)) == 0
    capsys.readouterr()

    assert cli.cmd_adopt(argparse.Namespace(path=None, dry_run=True)) == 0
    assert "`adopt` would migrate it first" in capsys.readouterr().out
    assert original.differences(M.read_digest(_db(project))) == [] and not is_adopted(project)

    assert cli.cmd_adopt(argparse.Namespace(path=None, dry_run=False)) == 0

    assert "Migrating it first." in capsys.readouterr().out
    (snapshot,) = M.list_snapshots(_db(project).parent)
    assert snapshot.reason == "before-migrate" and snapshot.digest == original
    assert is_adopted(project) and M.read_ledger_facts(_db(project)).schema_current
    assert json.loads(M.inventory_path(project).read_text())["count"] == len(LEGACY_RUNS)


# --- An adoption record that was not made on this machine ------------------------


def _shipped_project(base: Path, name: str = "cloned") -> Path:
    """A folder that arrives with its own adoption record: a cloned repository
    that committed its `.metaensemble/`, or a folder copied from another machine."""
    project = base / name
    meta = project / ".metaensemble"
    (meta / "state").mkdir(parents=True)
    (meta / "adoption.json").write_text(json.dumps({
        "schema": 1, "adopted_at": "2026-11-01T00:00:00+00:00",
        "framework_version": "0.4.0", "adoption_id": "made-somewhere-else",
    }))
    return project


def test_an_adoption_record_from_elsewhere_is_not_acted_on(tmp_path, home, monkeypatch, capsys):
    from metaensemble.lib.project import has_unrecognized_adoption, resolve_project

    project = _shipped_project(tmp_path)
    monkeypatch.chdir(project)

    assert has_unrecognized_adoption(project) and not is_adopted(project)
    assert resolve_project(cwd=project) is None, "a folder cannot adopt itself"

    assert cli.main(["ledger", "recent"]) == 2
    assert "was not made on this machine" in capsys.readouterr().err

    with pytest.raises(M.MigrationError, match="was not made on this machine"):
        M.migrate_project(project)
    assert not (project / ".metaensemble" / "state" / "department.db").exists()

    # Adopting it here is the decision to trust it.
    assert cli.main(["init", "--force"]) == 0
    assert is_adopted(project) and not has_unrecognized_adoption(project)
    assert resolve_project(cwd=project).root == project.resolve()
    assert json.loads((project / ".metaensemble" / "adoption.json").read_text())["adoption_id"] == "made-somewhere-else"


def test_unadopt_forgets_the_adoption(tmp_path, home):
    from metaensemble.lib.project import registry_path, remove_adoption, write_adoption

    project = tmp_path / "proj"
    project.mkdir()
    record = write_adoption(project)
    assert record.adoption_id in json.loads(registry_path().read_text())["adoptions"]

    assert remove_adoption(project) is True

    assert record.adoption_id not in json.loads(registry_path().read_text())["adoptions"]
    # Putting the same record file back does not bring the adoption back.
    (project / ".metaensemble" / "adoption.json").write_text(json.dumps({
        "schema": 1, "adopted_at": record.adopted_at,
        "framework_version": record.framework_version, "adoption_id": record.adoption_id,
    }))
    assert not is_adopted(project)


def _adoptions() -> dict:
    from metaensemble.lib.project import registry_path

    return json.loads(registry_path().read_text())["adoptions"]


def test_a_copy_of_an_adopted_project_is_not_adopted(tmp_path, home, monkeypatch, capsys):
    """An adoption counts only in the folder it was made in. A copy of the project
    carries the same record, and that alone does not make the copy adopted."""
    from metaensemble.lib.project import (
        adoption_made_for,
        has_unrecognized_adoption,
        read_adoption,
        resolve_project,
        write_adoption,
    )

    original = tmp_path / "original"
    original.mkdir()
    record = write_adoption(original)
    copy = tmp_path / "copy"
    shutil.copytree(original, copy)

    assert is_adopted(original)
    assert has_unrecognized_adoption(copy) and not is_adopted(copy)
    assert adoption_made_for(copy) == original.resolve()
    assert resolve_project(cwd=copy) is None and resolve_project(cwd=original).root == original.resolve()

    monkeypatch.chdir(copy)
    assert cli.main(["ledger", "recent"]) == 2
    said = capsys.readouterr().err
    assert "was made for" in said and "copied or moved" in said and "metaensemble adopt" in said

    with pytest.raises(M.MigrationError, match="was made for"):
        M.migrate_project(copy)

    # Adopting the copy makes it a project of its own and takes nothing from the original.
    assert cli.main(["init", "--force"]) == 0
    assert is_adopted(copy) and is_adopted(original)
    assert read_adoption(original).adoption_id == record.adoption_id
    assert read_adoption(copy).adoption_id != record.adoption_id
    assert _adoptions()[record.adoption_id]["root"] == str(original.resolve())
    assert _adoptions()[read_adoption(copy).adoption_id]["root"] == str(copy.resolve())


def test_a_project_that_was_moved_is_adopted_again_where_it_is(tmp_path, home, monkeypatch, capsys):
    """Moving or renaming an adopted project leaves it not adopted: the list names the
    folder it was adopted in. Running `adopt` in the new place records where it is now,
    and the project keeps its record and everything in it."""
    from metaensemble.lib.project import adoption_copied_from, has_unrecognized_adoption, read_adoption, write_adoption

    before = tmp_path / "before"
    before.mkdir()
    record = write_adoption(before)
    (before / ".metaensemble" / "state").mkdir()
    after = tmp_path / "after"
    before.rename(after)

    assert has_unrecognized_adoption(after) and not is_adopted(after)
    assert adoption_copied_from(after) is None, "a moved project is not a copy"
    monkeypatch.chdir(after)
    assert cli.main(["ledger", "recent"]) == 2
    assert "was made for" in capsys.readouterr().err

    assert cli.main(["init", "--force"]) == 0
    assert is_adopted(after)
    assert read_adoption(after).adoption_id == record.adoption_id, "a moved project keeps its record"
    assert _adoptions()[record.adoption_id]["root"] == str(after.resolve())
    assert list(_adoptions()) == [record.adoption_id], "the move left a second entry behind"


def test_unadopting_a_copy_leaves_the_original_adopted(tmp_path, home):
    from metaensemble.lib.project import remove_adoption, write_adoption

    original = tmp_path / "original"
    original.mkdir()
    record = write_adoption(original)
    copy = tmp_path / "copy"
    (copy / ".metaensemble").mkdir(parents=True)
    (copy / ".metaensemble" / "adoption.json").write_bytes(
        (original / ".metaensemble" / "adoption.json").read_bytes())

    assert remove_adoption(copy) is True

    assert not (copy / ".metaensemble" / "adoption.json").exists()
    assert is_adopted(original) and record.adoption_id in _adoptions()


def test_the_adopted_folder_is_recognized_however_its_path_is_spelled(tmp_path, home):
    """The check is on the folder, not on the text of its path: a link to the adopted
    folder is that folder, and a path with `..` in it is too."""
    from metaensemble.lib.project import resolve_project, write_adoption

    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    write_adoption(project)
    link = tmp_path / "link"
    link.symlink_to(project, target_is_directory=True)

    assert is_adopted(link)
    assert is_adopted(project / "src" / "..")
    assert resolve_project(cwd=link / "src").root == project.resolve()


def test_a_list_entry_without_a_folder_adopts_nothing(tmp_path, home):
    """An entry written by hand, or by a build that kept no folder, is not a blanket
    permission for every folder that carries the record."""
    from metaensemble.lib.project import registry_path, write_adoption

    project = tmp_path / "proj"
    project.mkdir()
    record = write_adoption(project)
    registry_path().write_text(json.dumps({"schema": 1, "adoptions": {record.adoption_id: {}}}))

    assert not is_adopted(project)
    write_adoption(project)
    assert is_adopted(project)


# --- Restoring while something else has the Ledger open ---------------------------


def test_restore_with_a_reader_connected(tmp_path, home):
    """A long-lived reader, such as the MCP server, has the Ledger open. The restore
    goes through SQLite and the reader sees the restored contents afterwards."""
    project = _legacy_project(tmp_path)
    db = _db(project)
    snapshot = M.take_snapshot(db.parent)
    with closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("DELETE FROM runs WHERE run_id = 'run-a1'")

    reader = sqlite3.connect(db, isolation_level=None)
    try:
        assert reader.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == len(LEGACY_RUNS) - 1

        result = M.restore_snapshot(db.parent, snapshot.path)

        assert result.runs_restored == len(LEGACY_RUNS)
        assert reader.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == len(LEGACY_RUNS)
        assert reader.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        reader.close()


def test_restore_waits_for_a_writer_and_gives_up_without_changing_anything(tmp_path, home, monkeypatch):
    """Another process is in the middle of a write. The restore does not replace the
    file under it: it waits, then stops and leaves the Ledger as it is."""
    project = _legacy_project(tmp_path)
    db = _db(project)
    snapshot = M.take_snapshot(db.parent)
    monkeypatch.setattr(M, "BUSY_SECONDS", 0.3)

    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("DELETE FROM runs WHERE run_id = 'run-a2'")

        with pytest.raises(M.SnapshotError):
            M.restore_snapshot(db.parent, snapshot.path)

        writer.execute("COMMIT")
    finally:
        writer.close()
    assert "run-a2" not in _ids(db), "the writer's own change stands"
    assert sorted(_ids(db)) == sorted(r[0] for r in LEGACY_RUNS if r[0] != "run-a2")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
