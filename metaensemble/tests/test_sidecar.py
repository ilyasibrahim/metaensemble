"""Unit tests for the pending-Run sidecar (`metaensemble.lib.sidecar`)."""
from __future__ import annotations

from pathlib import Path

from metaensemble.lib.sidecar import (
    PendingRun,
    delete_pending,
    pending_by_agent_id,
    pendings_for_session,
    pending_dir,
    read_pending,
    update_pending,
    write_pending,
)


def _sample(**overrides) -> PendingRun:
    base = dict(
        run_id="run-001",
        session_id="sess-A",
        executor_id="exec-1",
        task_id="task-001",
        role_id="backend",
        model_tier="sonnet",
        started_ts="2026-05-14T10:00:00",
        window_id="2026-05-14T10",
        estimated_tokens_in=500,
    )
    base.update(overrides)
    return PendingRun(**base)


def test_write_then_read_roundtrips(tmp_path: Path):
    state = tmp_path / "state"
    pending = _sample()
    write_pending(state, pending)
    loaded = read_pending(state, pending.run_id)
    assert loaded is not None
    assert loaded.run_id == pending.run_id
    assert loaded.session_id == pending.session_id
    assert loaded.estimated_tokens_in == 500


def test_read_pending_returns_none_when_absent(tmp_path: Path):
    assert read_pending(tmp_path / "state", "nonexistent") is None


def test_pendings_for_session_are_scoped_and_ordered(tmp_path: Path):
    state = tmp_path / "state"
    write_pending(state, _sample(run_id="run-b", started_ts="2026-05-14T10:05:00"))
    write_pending(state, _sample(run_id="run-a", started_ts="2026-05-14T10:00:00"))
    write_pending(state, _sample(run_id="run-other", session_id="sess-B"))
    assert [p.run_id for p in pendings_for_session(state, "sess-A")] == ["run-a", "run-b"]
    assert pendings_for_session(state, "sess-none") == []


def test_update_pending_merges_and_removes_keys(tmp_path: Path):
    state = tmp_path / "state"
    write_pending(state, _sample(extra={"tool_use_id": "T1"}))
    updated = update_pending(state, "run-001", agent_id="AG1", background=True)
    assert updated is not None and updated.extra == {"tool_use_id": "T1", "agent_id": "AG1", "background": True}
    assert read_pending(state, "run-001").extra["agent_id"] == "AG1"
    cleared = update_pending(state, "run-001", background=None)
    assert "background" not in cleared.extra
    # A Run that was already written has no sidecar left to update.
    assert update_pending(state, "run-gone", agent_id="AG9") is None
    assert not list(pending_dir(state).glob("*.tmp"))


def test_pending_by_agent_id_finds_the_bound_run(tmp_path: Path):
    state = tmp_path / "state"
    write_pending(state, _sample(run_id="run-1", extra={"agent_id": "AG1"}))
    write_pending(state, _sample(run_id="run-2", extra={"agent_id": "AG2"}))
    assert pending_by_agent_id(state, "AG2").run_id == "run-2"
    assert pending_by_agent_id(state, "AG3") is None
    assert pending_by_agent_id(state, "") is None


def test_delete_pending_removes_file(tmp_path: Path):
    state = tmp_path / "state"
    write_pending(state, _sample())
    assert delete_pending(state, "run-001") is True
    assert delete_pending(state, "run-001") is False
    assert not (pending_dir(state) / "run-001.json").exists()


def test_pending_dir_is_under_state(tmp_path: Path):
    assert pending_dir(tmp_path) == tmp_path / "pending"
