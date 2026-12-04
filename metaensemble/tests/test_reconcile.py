"""When a pending Run may be written to the Ledger, and as what.

These tests drive `metaensemble.lib.lifecycle` directly. The rules:

- at the end of a turn, a background Run the runtime no longer lists is over,
  and that confirms its last stop was the end; one it still lists is left
  alone; when the runtime could not be asked, nothing is confirmed and
  background Runs wait;
- when the session is seen to end, everything it still has pending is over;
- at the start of another session, nothing of another session's is closed
  until the horizon, whether or not a stop was seen;
- `metaensemble reconcile` is a person saying the Runs are over;
- a stop that was seen and never confirmed supplies the report and not an
  exact end time.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from metaensemble.lib import session_index
from metaensemble.lib.ledger import Ledger
from metaensemble.lib.lifecycle import (
    END_HORIZON,
    END_NOT_LISTED,
    END_OPERATOR,
    END_SESSION_END,
    END_SUBAGENT_STOP,
    END_TURN_ENDED,
    settle_by_operator,
    settle_session_end,
    settle_stale,
    settle_turn,
)
from metaensemble.lib.sidecar import PendingRun, iter_pending, pending_dir, write_pending

MIGRATION = Path(__file__).resolve().parent.parent / "state" / "migrations" / "001_init.sql"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest.fixture
def state_root(tmp_path: Path) -> Path:
    """A project state directory with a Role, an Executor and a Task in its Ledger."""
    state = tmp_path / "proj" / ".metaensemble" / "state"
    state.mkdir(parents=True)
    ledger = Ledger(db_path=state / "department.db")
    ledger.initialize(MIGRATION.read_text())
    ledger._conn.execute(
        "INSERT INTO roles (role_id, version, spec_path, model_tier, created_ts) VALUES (?,?,?,?,?)",
        ("backend", "1.0.0", "roles/backend.md", "sonnet", _now()),
    )
    ledger._conn.execute(
        "INSERT INTO executors (executor_id, alias, role_id, parent_executor_id, created_ts, last_seen_ts, status) "
        "VALUES (?,?,?,?,?,?,?)",
        ("exec-1", "be-1", "backend", None, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", "active"),
    )
    ledger._conn.execute(
        "INSERT INTO tasks (task_id, task_type, status, created_ts) VALUES (?,?,?,?)",
        ("task-001", "test", "in_progress", _now()),
    )
    ledger.close()
    return state


def _pending(run_id: str = "run-001", *, session: str = "sess-A", started: str | None = None,
             executor: str = "exec-1", **extra) -> PendingRun:
    return PendingRun(
        run_id=run_id, session_id=session, executor_id=executor, task_id="task-001",
        role_id="backend", model_tier="sonnet", started_ts=started or _now(),
        window_id="2026-05-19T07", estimated_tokens_in=500, extra=dict(extra),
    )


def _background(run_id: str = "run-001", agent: str = "AG1", *, stop: str | None = None, **kw) -> PendingRun:
    extra = {"agent_id": agent, "background": True}
    if stop is not None:
        extra["stop"] = {"ts": "2026-05-19T07:30:00+00:00", "last_message": stop, "agent_transcript": None}
    return _pending(run_id, **extra, **kw)


def _rows(state: Path) -> list[dict]:
    con = sqlite3.connect(state / "department.db")
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY run_id")]
    con.close()
    return rows


def _listed(agent: str) -> list[dict]:
    return [{"id": agent, "type": "subagent", "status": "running"}]


# --- the end of a turn ------------------------------------------------------


def test_foreground_run_still_pending_at_turn_end_is_unknown(state_root):
    write_pending(state_root, _pending())
    written = settle_turn([state_root], "sess-A", [])
    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_TURN_ENDED and row["end_exact"] == 0
    assert row["runtime_outcome"] == "ended_unobserved"
    assert iter_pending(state_root) == []


def test_turn_end_leaves_other_sessions_alone(state_root):
    write_pending(state_root, _pending("run-mine", session="sess-A"))
    write_pending(state_root, _pending("run-theirs", session="sess-B"))
    settle_turn([state_root], "sess-A", [])
    assert [r["run_id"] for r in _rows(state_root)] == ["run-mine"]
    assert [p.run_id for p in iter_pending(state_root)] == ["run-theirs"]


def test_background_run_the_runtime_lists_is_left_alone(state_root):
    write_pending(state_root, _background(stop="Done."))
    assert settle_turn([state_root], "sess-A", _listed("AG1")) == []
    assert _rows(state_root) == [] and len(iter_pending(state_root)) == 1


def test_background_run_no_longer_listed_is_written_from_its_stop(state_root):
    write_pending(state_root, _background(stop="Finished the migration."))
    written = settle_turn([state_root], "sess-A", [])
    assert [w.outcome for w in written] == ["ok"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_SUBAGENT_STOP and row["end_exact"] == 1
    assert row["ended_ts"] == "2026-05-19T07:30:00+00:00"
    assert row["reported_outcome"] == "ok" and row["runtime_outcome"] == "completed"


def test_background_run_no_longer_listed_without_a_stop_is_unknown(state_root):
    write_pending(state_root, _background())
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["outcome"] == "unknown" and row["end_evidence"] == END_NOT_LISTED and row["end_exact"] == 0


def test_when_the_runtime_cannot_be_asked_a_stop_alone_closes_nothing(state_root):
    """Another hook can block a stop. Without the runtime's list nothing says
    whether that happened, so both Runs wait for the session to end."""
    write_pending(state_root, _background("run-seen", "AG1", stop="Done."))
    write_pending(state_root, _background("run-unseen", "AG2"))
    assert settle_turn([state_root], "sess-A", None) == []      # no background_tasks key at all
    assert _rows(state_root) == []
    assert sorted(p.run_id for p in iter_pending(state_root)) == ["run-seen", "run-unseen"]


def test_an_agent_listed_well_after_its_stop_carried_on(state_root):
    """Listed as running long after the stop: the stop did not end the Run."""
    write_pending(state_root, _background(stop="First attempt."))     # stopped months ago
    assert settle_turn([state_root], "sess-A", _listed("AG1")) == []
    assert iter_pending(state_root)[0].extra["stop"].get("seen_running_after")

    # Gone from the list later, with no further stop seen: its end was not observed.
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["outcome"] == "unknown" and row["end_evidence"] == END_NOT_LISTED and row["end_exact"] == 0
    assert "carried on after its last observed stop" in row["failure_reason"]
    assert row["reported_outcome"] == "ok", "what it said at that stop is kept as what it reported"


def test_an_agent_listed_in_the_same_moment_as_its_stop_did_not_carry_on(state_root):
    run = _background()
    run.extra["stop"] = {"ts": _now(), "last_message": "Done.", "agent_transcript": None}
    write_pending(state_root, run)
    assert settle_turn([state_root], "sess-A", _listed("AG1")) == []
    assert "seen_running_after" not in iter_pending(state_root)[0].extra["stop"]
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["outcome"] == "ok" and row["end_evidence"] == END_SUBAGENT_STOP and row["end_exact"] == 1


def test_settling_twice_writes_one_row(state_root):
    write_pending(state_root, _background(stop="Done."))
    settle_turn([state_root], "sess-A", [])
    settle_turn([state_root], "sess-A", [])
    assert len(_rows(state_root)) == 1


def test_a_run_already_recorded_is_only_cleaned_up(state_root):
    write_pending(state_root, _background(stop="Done."))
    settle_turn([state_root], "sess-A", [])
    write_pending(state_root, _background(stop="A stale duplicate."))     # a restored sidecar
    assert settle_turn([state_root], "sess-A", []) == []
    assert len(_rows(state_root)) == 1 and iter_pending(state_root) == []


# --- the end of the session -------------------------------------------------


def test_session_end_records_a_running_run_as_interrupted(state_root):
    write_pending(state_root, _background())
    written = settle_session_end([state_root], "sess-A")
    assert [w.outcome for w in written] == ["interrupted"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_SESSION_END and row["end_exact"] == 0
    assert row["tokens_out"] == 0 and row["verified_state"] == "not_run"


def test_session_end_writes_a_stopped_run_from_its_stop_without_an_exact_end(state_root):
    """The stop supplies the report. Nothing confirmed it was the end, so its
    time is not recorded as the end: the Run is closed with "ended by"."""
    write_pending(state_root, _background(stop="All done."))
    settle_session_end([state_root], "sess-A")
    row = _rows(state_root)[0]
    assert row["outcome"] == "ok" and row["reported_outcome"] == "ok" and row["runtime_outcome"] == "completed"
    assert row["end_evidence"] == END_SESSION_END and row["end_exact"] == 0
    assert row["ended_ts"] != "2026-05-19T07:30:00+00:00"


def test_session_end_after_a_stop_that_did_not_end_the_run_is_interrupted(state_root):
    write_pending(state_root, _background(stop="First attempt."))
    settle_turn([state_root], "sess-A", _listed("AG1"))            # still running, long after the stop
    settle_session_end([state_root], "sess-A")
    row = _rows(state_root)[0]
    assert row["outcome"] == "interrupted" and row["runtime_outcome"] == "ended_unobserved"
    assert row["end_evidence"] == END_SESSION_END and row["end_exact"] == 0
    assert "did not end it" in row["failure_reason"]


def test_session_end_forgets_the_session_index(state_root, isolated_home):
    session_index.add("sess-A", state_root)
    write_pending(state_root, _pending())
    settle_session_end([state_root], "sess-A")
    assert session_index.state_dirs("sess-A") == []


def test_budget_kill_is_named_from_the_session_transcript(state_root, tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"type": "result", "subtype": "error_max_budget_usd"}) + "\n")
    write_pending(state_root, _pending(transcript_path=str(transcript)))
    settle_session_end([state_root], "sess-A")
    row = _rows(state_root)[0]
    assert row["outcome"] == "budget_exceeded" and "budget" in row["failure_reason"]


def test_recording_failure_is_named_from_the_hook_log(state_root):
    log = state_root.parent / "hooks" / "log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({
        "ts": "2026-05-19T07:10:00+00:00", "kind": "post-task-failed",
        "message": "boom", "context": {"run_id": "run-001"},
    }) + "\n")
    write_pending(state_root, _pending())
    settle_session_end([state_root], "sess-A")
    row = _rows(state_root)[0]
    assert row["outcome"] == "recording_failed" and "boom" in row["failure_reason"]


def test_executor_last_seen_follows_the_run(state_root):
    write_pending(state_root, _background(stop="Done."))
    settle_turn([state_root], "sess-A", [])
    con = sqlite3.connect(state_root / "department.db")
    last_seen = con.execute("SELECT last_seen_ts FROM executors WHERE executor_id = ?", ("exec-1",)).fetchone()[0]
    con.close()
    assert last_seen == "2026-05-19T07:30:00+00:00"


# --- the start of another session -------------------------------------------


def test_age_alone_closes_nothing(state_root):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    write_pending(state_root, _background(started=old))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert written == [] and [p.run_id for p in unresolved] == ["run-001"]
    assert _rows(state_root) == []


def test_past_the_horizon_a_run_is_unknown_with_no_invented_end(state_root):
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    write_pending(state_root, _background(started=old))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert [w.outcome for w in written] == ["unknown"] and unresolved == []
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_HORIZON and row["end_exact"] == 0
    assert row["tokens_out"] == 0


def test_another_session_starting_closes_nothing_even_after_a_stop(state_root):
    """A stop is an attempt, and the session it belongs to may be open in
    another window. Another session starting confirms nothing."""
    write_pending(state_root, _background(stop="Done."))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert written == [] and [p.run_id for p in unresolved] == ["run-001"]
    assert _rows(state_root) == [] and len(iter_pending(state_root)) == 1


def test_past_the_horizon_a_stopped_run_is_closed_from_its_stop_without_an_exact_end(state_root):
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    write_pending(state_root, _background(stop="Done.", started=old))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert [w.outcome for w in written] == ["ok"] and unresolved == []
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_HORIZON and row["end_exact"] == 0
    assert row["ended_ts"] != "2026-05-19T07:30:00+00:00"


def test_the_starting_sessions_own_runs_are_not_touched(state_root):
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    write_pending(state_root, _background(started=old))
    written, unresolved = settle_stale(state_root, current_session="sess-A")
    assert written == [] and unresolved == []
    assert len(iter_pending(state_root)) == 1


def test_horizon_is_configurable(state_root):
    budgets = state_root.parent / "budgets.yaml"
    budgets.write_text("lifecycle:\n  unresolved_horizon_days: 1\n")
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    write_pending(state_root, _background(started=old))
    written, _ = settle_stale(state_root, current_session="sess-new")
    assert [w.outcome for w in written] == ["unknown"]


# --- a record the Ledger refuses --------------------------------------------


def test_unwritable_record_is_quarantined_once_and_the_rest_proceed(state_root):
    write_pending(state_root, _pending("run-bad", executor="exec-missing"))     # no such Executor
    write_pending(state_root, _pending("run-good"))
    written = settle_turn([state_root], "sess-A", [])
    assert [w.run_id for w in written] == ["run-good"]
    quarantined = pending_dir(state_root) / "quarantine" / "run-bad.json"
    assert quarantined.exists()
    assert iter_pending(state_root) == []                # no longer scanned
    assert settle_turn([state_root], "sess-A", []) == []  # and not retried


def test_model_tier_given_as_an_object_is_recorded_as_text(state_root):
    data = {
        "run_id": "run-obj", "session_id": "sess-A", "executor_id": "exec-1", "task_id": "task-001",
        "role_id": "backend", "model_tier": {"id": "claude-sonnet-5", "display_name": "Sonnet"},
        "started_ts": _now(), "window_id": "2026-05-19T07", "estimated_tokens_in": 5,
    }
    pending_dir(state_root).mkdir(parents=True, exist_ok=True)
    (pending_dir(state_root) / "run-obj.json").write_text(json.dumps(data))
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["model"] == "claude-sonnet-5" and row["requested_model_tier"] == "claude-sonnet-5"


# --- the operator's command -------------------------------------------------


def test_operator_closes_pending_runs_as_unknown(state_root):
    write_pending(state_root, _background("run-seen", "AG1", stop="Done."))
    write_pending(state_root, _background("run-unseen", "AG2"))
    closed = settle_by_operator(state_root)
    assert sorted(c.outcome for c in closed) == ["ok", "unknown"]
    by_id = {r["run_id"]: r for r in _rows(state_root)}
    assert by_id["run-unseen"]["end_evidence"] == END_OPERATOR
    assert "metaensemble reconcile" in by_id["run-unseen"]["failure_reason"]
    # The one that was seen to stop keeps its report, and no exact end either.
    assert by_id["run-seen"]["end_evidence"] == END_OPERATOR and by_id["run-seen"]["end_exact"] == 0


def test_operator_dry_run_and_age_filter_write_nothing(state_root):
    write_pending(state_root, _pending())
    assert len(settle_by_operator(state_root, dry_run=True)) == 1
    assert settle_by_operator(state_root, older_than=timedelta(hours=1)) == []
    assert _rows(state_root) == [] and len(iter_pending(state_root)) == 1


def test_nothing_pending_is_nothing_to_do(state_root):
    assert settle_turn([state_root], "sess-A", []) == []
    assert settle_session_end([state_root], "sess-A") == []
    assert settle_stale(state_root) == ([], [])
    assert settle_by_operator(state_root) == []


# --- the schema -------------------------------------------------------------


def test_a_database_from_an_earlier_release_gains_the_unknown_outcome(tmp_path):
    """The outcome CHECK constraint is rebuilt once, and every row survives it."""
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(MIGRATION.read_text().replace(",\n                     'unknown'", ""))
    con.execute("INSERT INTO roles VALUES ('backend','1','r.md','sonnet','t')")
    con.execute("INSERT INTO executors VALUES ('exec-1','be-1','backend',NULL,'t','t','active')")
    con.execute("INSERT INTO tasks (task_id, task_type, status, created_ts) VALUES ('task-001','t','open','t')")
    con.execute(
        "INSERT INTO runs (run_id, executor_id, task_id, model, tokens_in, tokens_out, window_id, "
        "started_ts, ended_ts, outcome) VALUES ('old-run','exec-1','task-001','sonnet',1,2,'w','s','e','ok')"
    )
    con.commit()
    assert "'unknown'" not in con.execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()[0]
    con.close()

    ledger = Ledger(db_path=db)
    ledger.initialize(MIGRATION.read_text())
    ledger.initialize(MIGRATION.read_text())          # twice: the rebuild is a no-op the second time
    ddl = ledger._conn.execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()[0]
    assert "'unknown'" in ddl
    runs = ledger.get_recent_runs(limit=10)
    assert [(r.run_id, r.outcome, r.tokens_out) for r in runs] == [("old-run", "ok", 2)]
    assert runs[0].runtime_outcome is None and runs[0].writer_version is None     # legacy rows keep nulls
    indexes = {r[0] for r in ledger._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_runs_window", "idx_runs_executor", "idx_runs_task", "idx_runs_ended_ts"} <= indexes
    assert ledger._conn.execute("PRAGMA foreign_key_check").fetchall() == []
    ledger.close()
