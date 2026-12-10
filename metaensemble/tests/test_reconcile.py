"""When a pending Run may be written to the Ledger, and as what.

These tests drive `metaensemble.lib.lifecycle` directly. The rules:

- at the end of a turn, a background Run the runtime no longer lists is over.
  Its last stop is confirmed as the end when the runtime did not list it as
  running after that stop and the agent's own transcript ends there. One it
  still lists is left alone. When the runtime could not be asked, nothing is
  confirmed and background Runs wait;
- when the session is seen to end, everything it still has pending is over;
- at the start of another session, nothing of another session's is closed
  until the horizon, whether or not a stop was seen;
- `metaensemble reconcile` is a person closing the records;
- a stop that was seen and never confirmed supplies the report and nothing
  else: however the record is closed afterwards, it never says the Run
  completed.
"""
from __future__ import annotations

import itertools
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from metaensemble.lib import session_index
from metaensemble.lib.ledger import Ledger, ended_ts_is
from metaensemble.lib.lifecycle import (
    END_HORIZON,
    END_NOT_LISTED,
    END_OPERATOR,
    END_SESSION_END,
    END_SUBAGENT_STOP,
    END_TURN_ENDED,
    REASON_CARRIED_ON_AFTER_STOP,
    record_stop,
    settle_by_operator,
    settle_session_end,
    settle_stale,
    settle_turn,
)
from metaensemble.lib.sidecar import PendingRun, iter_pending, pending_dir, write_pending
from metaensemble.tests.agent_transcripts import ended_transcript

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


# Where the current test's agent transcripts go, and a number for each one written.
_TRANSCRIPTS: list[Path] = []
_NUMBER = itertools.count()


@pytest.fixture(autouse=True)
def _a_folder_for_transcripts(tmp_path: Path):
    _TRANSCRIPTS[:] = [tmp_path / "agent-transcripts"]
    yield
    _TRANSCRIPTS.clear()


def _ended(agent: str = "AG1", said: str = "Done.", *, stopped: datetime | None = None) -> str:
    """The agent's own transcript, ending where it stopped. The runtime names one with every stop,
    and a stop is confirmed only on what it shows. `stopped`: when the stop was seen (now, if not given)."""
    return str(ended_transcript(_TRANSCRIPTS[0] / str(next(_NUMBER)), agent, said, stopped=stopped))


def _pending(run_id: str = "run-001", *, session: str = "sess-A", started: str | None = None,
             executor: str = "exec-1", **extra) -> PendingRun:
    return PendingRun(
        run_id=run_id, session_id=session, executor_id=executor, task_id="task-001",
        role_id="backend", model_tier="sonnet", started_ts=started or _now(),
        window_id="2026-05-19T07", estimated_tokens_in=500, extra=dict(extra),
    )


def _background(run_id: str = "run-001", agent: str = "AG1", *, stop: str | None = None,
                listed: bool = True, **kw) -> PendingRun:
    """A background Run. `listed`: the runtime's list has shown its agent, as it does while one runs."""
    extra = {"agent_id": agent, "background": True}
    if listed:
        extra["seen_listed"] = True
    if stop is not None:
        at = "2026-05-19T07:30:00+00:00"
        extra["stop"] = {"ts": at, "last_message": stop,
                         "agent_transcript": _ended(agent, stop, stopped=datetime.fromisoformat(at))}
    return _pending(run_id, **extra, **kw)


def _rows(state: Path) -> list[dict]:
    con = sqlite3.connect(state / "department.db")
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY run_id")]
    con.close()
    return rows


def _listed(agent: str) -> list[dict]:
    return [{"id": agent, "type": "subagent", "status": "running"}]


def _report(state: Path, row: dict) -> str:
    """The Run's saved output."""
    return (state.parent.parent / row["deliverable_path"]).read_text().strip()


def _stopped(ago: timedelta, said: str = "Done.", **kw) -> PendingRun:
    """A background Run whose stop was seen `ago`."""
    run = _background(**kw)
    at = datetime.now(timezone.utc) - ago
    run.extra["stop"] = {"ts": at.isoformat(), "last_message": said,
                         "agent_transcript": _ended(run.extra["agent_id"], said, stopped=at)}
    return run


# How long before the runtime's listing the stop was seen. The rule is the
# same for all of them: no number of seconds decides anything.
GAPS = pytest.mark.parametrize(
    "gap", [timedelta(0), timedelta(seconds=1), timedelta(seconds=6), timedelta(days=200)],
    ids=["the same moment", "a second", "six seconds", "months"],
)


# --- the end of a turn ------------------------------------------------------


def test_foreground_run_still_pending_at_turn_end_is_unknown(state_root):
    """The reason says what was seen: no result was recorded. Whether one was ever sent is not known."""
    write_pending(state_root, _pending())
    written = settle_turn([state_root], "sess-A", [])
    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_TURN_ENDED and row["end_exact"] == 0
    assert row["runtime_outcome"] == "ended_unobserved"
    assert row["failure_reason"] == "the turn ended and no result of the dispatch had been recorded"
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
    assert ended_ts_is(row["end_evidence"]) == "ended_at"


def test_background_run_no_longer_listed_without_a_stop_is_unknown(state_root):
    """The reason says what was seen: the list no longer shows the Run, and no stop of it was observed."""
    write_pending(state_root, _background())
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["outcome"] == "unknown" and row["end_evidence"] == END_NOT_LISTED and row["end_exact"] == 0
    assert row["runtime_outcome"] == "ended_unobserved" and ended_ts_is(row["end_evidence"]) == "ended_by"
    assert row["failure_reason"] == "the runtime no longer lists the Run and no stop was observed"


def test_when_the_runtime_cannot_be_asked_a_stop_alone_closes_nothing(state_root):
    """Another hook can block a stop. Without the runtime's list nothing says
    whether that happened, so both Runs wait for the session to end."""
    write_pending(state_root, _background("run-seen", "AG1", stop="Done."))
    write_pending(state_root, _background("run-unseen", "AG2"))
    assert settle_turn([state_root], "sess-A", None) == []      # no background_tasks key at all
    assert _rows(state_root) == []
    assert sorted(p.run_id for p in iter_pending(state_root)) == ["run-seen", "run-unseen"]


@GAPS
def test_a_run_listed_as_running_after_its_stop_is_not_confirmed_by_that_stop(state_root, gap):
    """Listed as running after the stop, the Run is no longer taken to have ended
    at it. A list drawn up a moment before the stop looks the same from here as
    a stop that was blocked, so the answer does not depend on how soon it was."""
    write_pending(state_root, _stopped(gap))
    assert settle_turn([state_root], "sess-A", _listed("AG1")) == []
    assert iter_pending(state_root)[0].extra["stop"].get("seen_running_after")

    # Gone from the list later, with no further stop seen: it is over, and nobody saw how.
    settle_turn([state_root], "sess-A", [])
    row = _rows(state_root)[0]
    assert row["outcome"] == "unknown" and row["runtime_outcome"] == "ended_unobserved"
    assert row["end_evidence"] == END_NOT_LISTED and row["end_exact"] == 0
    assert "listed the Run as running after its last observed stop" in row["failure_reason"]
    assert row["reported_outcome"] == "ok", "what it said at that stop is kept as what it reported"
    assert _report(state_root, row) == "Done." and row["verified_state"] == "not_run"


def test_a_later_stop_that_the_runtime_confirms_is_the_end(state_root):
    """Listed as running after a first stop, the Run stops again. Its session then
    sees that the runtime no longer lists it. That later stop is confirmed: the
    Run completed, at that time, with what it said then."""
    write_pending(state_root, _stopped(timedelta(seconds=30), "First attempt."))
    settle_turn([state_root], "sess-A", _listed("AG1"))
    record_stop([state_root], agent_id="AG1", last_message="Second attempt. All tests pass.",
                agent_transcript=_ended(said="Second attempt. All tests pass."), session_id="sess-A")
    second = iter_pending(state_root)[0].extra["stop"]
    assert "seen_running_after" not in second, "a new stop starts with nothing held against it"

    written = settle_turn([state_root], "sess-A", [])
    assert [w.outcome for w in written] == ["ok"]
    row = _rows(state_root)[0]
    assert row["runtime_outcome"] == "completed" and row["reported_outcome"] == "ok"
    assert row["end_evidence"] == END_SUBAGENT_STOP and row["end_exact"] == 1
    assert row["ended_ts"] == second["ts"] and row["failure_reason"] is None
    assert _report(state_root, row) == "Second attempt. All tests pass."


def test_absence_from_the_list_counts_only_once_the_list_has_shown_the_agent(state_root):
    """Nothing promises that the runtime's list names an agent by the id the hooks know it by. An
    agent no list has shown is not taken to be gone because a list does not show it."""
    write_pending(state_root, _background(listed=False))
    assert settle_turn([state_root], "sess-A", []) == []
    assert settle_turn([state_root], "sess-A", [{"id": "task-001", "type": "subagent", "status": "running"}]) == []
    assert _rows(state_root) == [] and len(iter_pending(state_root)) == 1

    assert settle_turn([state_root], "sess-A", _listed("AG1")) == []          # shown now, and running
    assert iter_pending(state_root)[0].extra["seen_listed"] is True
    written = settle_turn([state_root], "sess-A", [])                         # shown before, gone now
    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_NOT_LISTED and row["runtime_outcome"] == "ended_unobserved"


def test_a_stop_notes_whether_the_list_showed_the_agent(state_root):
    """The stop event carries the runtime's list too. An agent on it has been shown by the list, and
    its absence later confirms the stop. An agent that is not on it has not."""
    write_pending(state_root, _background(listed=False))
    record_stop([state_root], agent_id="AG1", last_message="Done.", agent_transcript=_ended(), session_id="sess-A",
                background_tasks=[{"id": "task-001", "type": "subagent", "status": "running"}])
    assert "seen_listed" not in iter_pending(state_root)[0].extra
    assert settle_turn([state_root], "sess-A", []) == [], "an agent no list ever showed was taken to be gone"

    record_stop([state_root], agent_id="AG1", last_message="Done.", agent_transcript=_ended(), session_id="sess-A",
                background_tasks=_listed("AG1"))
    assert iter_pending(state_root)[0].extra["seen_listed"] is True
    written = settle_turn([state_root], "sess-A", [])
    assert [w.outcome for w in written] == ["ok"]
    row = _rows(state_root)[0]
    assert row["end_evidence"] == END_SUBAGENT_STOP and row["runtime_outcome"] == "completed"


THE_STOP_WAS_THE_END = ("nothing after it", "a note of the runtime's own after it",
                        "an earlier stop that was blocked, before it")
THE_AGENT_CARRIED_ON = ("what a hook told it", "what a hook told it, stamped before the stop",
                        "what a hook told it, then its next message", "a later ending whose stop was not seen")


@pytest.mark.parametrize("transcript_holds", THE_STOP_WAS_THE_END + THE_AGENT_CARRIED_ON)
def test_a_stop_is_confirmed_only_if_the_agents_transcript_ends_there(state_root, tmp_path, transcript_holds):
    """A stop that another hook blocks is followed, in the agent's own transcript, by what the hook
    told it and by its further messages. When the list no longer shows the agent and no later stop
    is on record, such a stop was not the Run's end.

    Two things show that the agent carried on, and either is enough: its transcript ends with
    something said to it after it had finished (whatever time that record carries), or the transcript
    holds work stamped after the stop."""
    stopped = datetime.now(timezone.utc) - timedelta(seconds=30)
    usage = {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    def at(seconds: float) -> str:
        return (stopped + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    def said(seconds: float, ident: str, stop_reason: str = "end_turn") -> dict:
        content = ([{"type": "text", "text": "Done."}] if stop_reason == "end_turn" else
                   [{"type": "tool_use", "id": f"tu-{ident}", "name": "Bash", "input": {"command": "echo more"}}])
        return {"type": "assistant", "timestamp": at(seconds),
                "message": {"role": "assistant", "id": ident, "stop_reason": stop_reason, "usage": usage,
                            "content": content}}

    def told(seconds: float) -> dict:
        return {"type": "user", "isMeta": True, "timestamp": at(seconds),
                "message": {"role": "user", "content": "Not finished yet."}}

    finished = said(-0.04, "m1")                 # the message the stop on record came after
    records = {
        "nothing after it": [finished],
        "a note of the runtime's own after it": [finished, {"type": "attachment", "timestamp": at(0.06)}],
        "an earlier stop that was blocked, before it": [said(-9, "m0"), told(-8.9), finished],
        "what a hook told it": [finished, told(0.005)],
        "what a hook told it, stamped before the stop": [finished, told(-0.01)],
        "what a hook told it, then its next message": [finished, told(0.005), said(1.3, "m2", "tool_use")],
        "a later ending whose stop was not seen": [finished, told(0.005), said(1.3, "m2")],
    }[transcript_holds]
    transcript = tmp_path / "agent-AG1.jsonl"
    transcript.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    run = _background()
    run.extra["stop"] = {"ts": stopped.isoformat(), "last_message": "Done.", "agent_transcript": str(transcript)}
    write_pending(state_root, run)

    settle_turn([state_root], "sess-A", [])

    row = _rows(state_root)[0]
    if transcript_holds in THE_STOP_WAS_THE_END:
        assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("ok", "completed", END_SUBAGENT_STOP)
        assert row["tokens_source"] == "transcript" and row["end_exact"] == 1
    else:
        assert (row["outcome"], row["runtime_outcome"], row["end_evidence"]) == ("unknown", "ended_unobserved",
                                                                              END_NOT_LISTED)
        assert row["failure_reason"] == REASON_CARRIED_ON_AFTER_STOP
        assert row["reported_outcome"] == "ok" and _report(state_root, row) == "Done."
        assert row["tokens_source"] == "transcript_partial" and row["end_exact"] == 0


NOT_READABLE = ("the stop names no transcript", "the transcript it names is not there",
                "the transcript holds none of the agent's messages", "the transcript's messages carry no time")


@pytest.mark.parametrize("transcript", NOT_READABLE)
def test_a_stop_whose_transcript_cannot_be_read_confirms_nothing(state_root, tmp_path, transcript):
    """A stop is confirmed on what the agent's own transcript shows. When that transcript cannot be
    read, a stop another hook blocked cannot be told from one that was the end, so the stop is not
    confirmed. The Run is recorded as over, with what it said kept and nothing claimed for it."""
    stopped = datetime.now(timezone.utc) - timedelta(seconds=30)
    message = {"role": "assistant", "id": "m1", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}],
               "usage": {"input_tokens": 10, "output_tokens": 20}}
    path = tmp_path / "agent-AG1.jsonl"
    if transcript == "the transcript holds none of the agent's messages":
        path.write_text(json.dumps({"type": "attachment", "timestamp": stopped.isoformat()}) + "\n")
    elif transcript == "the transcript's messages carry no time":
        path.write_text(json.dumps({"type": "assistant", "message": message}) + "\n")
    named = None if transcript == "the stop names no transcript" else str(path)
    run = _background()
    run.extra["stop"] = {"ts": stopped.isoformat(), "last_message": "Done.", "agent_transcript": named}
    write_pending(state_root, run)

    written = settle_turn([state_root], "sess-A", [])

    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert (row["runtime_outcome"], row["end_evidence"], row["end_exact"]) == ("ended_unobserved", END_NOT_LISTED, 0)
    assert row["failure_reason"] == ("the Run's own transcript could not be read to confirm its last observed stop, "
                                     "and its end was not seen")
    assert row["reported_outcome"] == "ok" and _report(state_root, row) == "Done."
    assert row["verified_state"] == "not_run" and row["tokens_source"] != "transcript"


STOPS_SHORT = ("the transcript stops at a tool call", "the transcript holds only what the agent was asked",
               "the transcript holds a result that ends the turn and none of the agent's messages")


@pytest.mark.parametrize("transcript", STOPS_SHORT)
def test_a_stop_is_not_confirmed_by_a_transcript_that_stops_short_of_the_agents_last_message(
        state_root, tmp_path, transcript):
    """The stop reported the agent's last message. A transcript that does not show the agent finished
    does not hold that end, so it cannot show what followed it either. The stop is not confirmed."""
    stopped = datetime.now(timezone.utc) - timedelta(seconds=30)

    def at(seconds: float) -> str:
        return (stopped + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    asked = {"type": "user", "timestamp": at(-9), "message": {"role": "user", "content": "Do the work."}}
    calls = {"type": "assistant", "timestamp": at(-5),
             "message": {"role": "assistant", "id": "m1", "stop_reason": "tool_use",
                         "usage": {"input_tokens": 10, "output_tokens": 20},
                         "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}]}}
    ends_the_turn = {"type": "user", "timestamp": at(-1), "toolEndsTurn": True,
                     "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1"}]}}
    records = {
        "the transcript stops at a tool call": [asked, calls],
        "the transcript holds only what the agent was asked": [asked],
        "the transcript holds a result that ends the turn and none of the agent's messages": [asked, ends_the_turn],
    }[transcript]
    path = tmp_path / "agent-AG1.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    run = _background()
    run.extra["stop"] = {"ts": stopped.isoformat(), "last_message": "Done.", "agent_transcript": str(path)}
    write_pending(state_root, run)

    written = settle_turn([state_root], "sess-A", [])

    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert (row["runtime_outcome"], row["end_evidence"], row["end_exact"]) == ("ended_unobserved", END_NOT_LISTED, 0)
    assert row["failure_reason"] == ("the Run's own transcript does not show the agent finished at its last "
                                     "observed stop, and its end was not seen")
    assert row["reported_outcome"] == "ok" and _report(state_root, row) == "Done."
    assert row["verified_state"] == "not_run" and row["tokens_source"] != "transcript"


def test_a_stop_seen_under_another_session_gives_that_session_nothing_to_confirm(state_root):
    """An agent can stop under a session id other than the one that dispatched it
    (after `/clear`). The stop is stored on its Run. The other session's turn
    ending confirms nothing: it has no pending Run of its own to confirm."""
    write_pending(state_root, _background())                      # dispatched by sess-A
    record_stop([state_root], agent_id="AG1", last_message="Done.", agent_transcript=_ended(),
                session_id="sess-B")
    assert settle_turn([state_root], "sess-B", []) == []
    assert _rows(state_root) == []
    assert iter_pending(state_root)[0].extra["stop"]["last_message"] == "Done."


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


def test_session_end_after_an_unconfirmed_stop_keeps_the_report_and_claims_nothing(state_root):
    """The session ending shows its Runs are over. It does not show that a stop
    seen earlier was the end, or that the Run completed."""
    write_pending(state_root, _background(stop="All done."))
    written = settle_session_end([state_root], "sess-A")
    assert [w.outcome for w in written] == ["unknown"]
    row = _rows(state_root)[0]
    assert row["outcome"] == "unknown" and row["runtime_outcome"] == "ended_unobserved"
    assert row["reported_outcome"] == "ok" and _report(state_root, row) == "All done."
    assert row["end_evidence"] == END_SESSION_END and row["end_exact"] == 0
    assert row["ended_ts"] != "2026-05-19T07:30:00+00:00", "the time of the stop was recorded as the end"
    assert "nothing confirmed that the stop was its end" in row["failure_reason"]
    assert row["verified_state"] == "not_run"


# --- closing a record is not evidence -----------------------------------------
#
# After a stop that nothing confirmed, a record can be closed three ways: its
# session ends, the horizon passes, or a person runs `metaensemble reconcile`.
# Before any of them the runtime may have listed the Run as running: at once,
# or later. In every combination the Run keeps its report and what it claims,
# and is never recorded as completed.

CLOSINGS = {
    # how the record is closed: (do it, end_evidence, runtime_outcome, what ended_ts is)
    "session end": (lambda state: settle_session_end([state], "sess-A"),
                    END_SESSION_END, "ended_unobserved", "ended_by"),
    "horizon": (lambda state: settle_stale(state, current_session="sess-new"),
                END_HORIZON, "unknown", "closed_at"),
    "operator": (lambda state: settle_by_operator(state),
                 END_OPERATOR, "unknown", "closed_at"),
}


@pytest.mark.parametrize("closing", sorted(CLOSINGS))
@pytest.mark.parametrize("listed", [None, timedelta(0), timedelta(seconds=6), timedelta(days=200)],
                         ids=["not listed again", "listed at once", "listed six seconds later",
                              "listed months later"])
def test_no_closing_after_an_unconfirmed_stop_says_the_run_completed(state_root, closing, listed):
    close, evidence, runtime, time_is = CLOSINGS[closing]
    started = (datetime.now(timezone.utc) - timedelta(days=300)).isoformat()      # past any horizon
    write_pending(state_root, _stopped(listed or timedelta(0), started=started))
    if listed is not None:
        assert settle_turn([state_root], "sess-A", _listed("AG1")) == []

    close(state_root)

    row = _rows(state_root)[0]
    assert row["runtime_outcome"] == runtime, "closing the record was taken as evidence the Run completed"
    assert row["outcome"] == "unknown"
    assert row["reported_outcome"] == "ok" and _report(state_root, row) == "Done."
    assert row["end_evidence"] == evidence and row["end_exact"] == 0
    assert ended_ts_is(row["end_evidence"]) == time_is
    assert row["verified_state"] == "not_run"
    was_listed = "listed the Run as running after its last observed stop" in row["failure_reason"]
    assert was_listed == (listed is not None), row["failure_reason"]
    assert iter_pending(state_root) == []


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
    # The horizon is how long a record is kept open. Reaching it does not show the Run ended.
    assert row["runtime_outcome"] == "unknown" and ended_ts_is(row["end_evidence"]) == "closed_at"
    assert "retention horizon" in row["failure_reason"]


def test_another_session_starting_closes_nothing_even_after_a_stop(state_root):
    """A stop is an attempt, and the session it belongs to may be open in
    another window. Another session starting confirms nothing."""
    write_pending(state_root, _background(stop="Done."))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert written == [] and [p.run_id for p in unresolved] == ["run-001"]
    assert _rows(state_root) == [] and len(iter_pending(state_root)) == 1


def test_past_the_horizon_a_stopped_run_is_closed_as_unknown_with_its_report(state_root):
    old = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat()
    write_pending(state_root, _background(stop="Done.", started=old))
    written, unresolved = settle_stale(state_root, current_session="sess-new")
    assert [w.outcome for w in written] == ["unknown"] and unresolved == []
    row = _rows(state_root)[0]
    assert row["runtime_outcome"] == "unknown" and row["reported_outcome"] == "ok"
    assert row["end_evidence"] == END_HORIZON and row["end_exact"] == 0
    assert row["ended_ts"] != "2026-05-19T07:30:00+00:00"
    assert "retention horizon" in row["failure_reason"]
    assert "nothing confirmed that the stop was its end" in row["failure_reason"]
    assert _report(state_root, row) == "Done."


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


def test_operator_closes_every_pending_record_as_unknown(state_root):
    """A person asking for the records to be closed is not evidence of how the
    Runs ended, or that they have. That holds for one that was seen to stop."""
    write_pending(state_root, _background("run-seen", "AG1", stop="Done."))
    write_pending(state_root, _background("run-unseen", "AG2"))
    closed = settle_by_operator(state_root)
    assert sorted(c.outcome for c in closed) == ["unknown", "unknown"]
    by_id = {r["run_id"]: r for r in _rows(state_root)}
    for row in by_id.values():
        assert row["runtime_outcome"] == "unknown" and row["outcome"] == "unknown"
        assert row["end_evidence"] == END_OPERATOR and row["end_exact"] == 0
        assert "metaensemble reconcile" in row["failure_reason"]
    # The one that was seen to stop keeps its report, and what it reported.
    assert by_id["run-seen"]["reported_outcome"] == "ok"
    assert _report(state_root, by_id["run-seen"]) == "Done."
    assert "nothing confirmed that the stop was its end" in by_id["run-seen"]["failure_reason"]
    assert by_id["run-unseen"]["reported_outcome"] is None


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


# --- what the Ledger itself refuses ---------------------------------------------


@pytest.mark.parametrize("claim, why", [
    (dict(outcome="ok", runtime_outcome="completed", end_evidence="operator", end_exact=0), "needs a delivered result"),
    (dict(outcome="ok", runtime_outcome="completed", end_evidence="horizon", end_exact=0), "needs a delivered result"),
    (dict(outcome="ok", runtime_outcome="completed", end_evidence="session_end", end_exact=0), "needs a delivered result"),
    (dict(outcome="ok", runtime_outcome="completed", end_evidence="not_listed", end_exact=0), "needs a delivered result"),
    (dict(outcome="ok", runtime_outcome="ended_unobserved", end_evidence="session_end", end_exact=0), "needs runtime_outcome"),
    (dict(outcome="partial", runtime_outcome="unknown", end_evidence="operator", end_exact=0), "needs runtime_outcome"),
    (dict(outcome="unknown", runtime_outcome="unknown", end_evidence="operator", end_exact=1), "end_exact must be 0"),
    (dict(outcome="ok", runtime_outcome="completed", end_evidence="subagent_stop", end_exact=0), "end_exact must be 1"),
    (dict(outcome="unknown", runtime_outcome="unknown", end_evidence="somebody said so", end_exact=0), "end_evidence must be one of"),
    # A claim with no observation named under it.
    (dict(outcome="ok", runtime_outcome="completed"), "names no end_evidence"),
    (dict(outcome="ok", tokens_source="transcript"), "names no end_evidence"),
    (dict(outcome="ok", end_exact=1), "names no end_evidence"),
    # A check result, or a whole-Run token figure, on a Run that was not seen to end.
    (dict(outcome="unknown", runtime_outcome="ended_unobserved", end_evidence="session_end", end_exact=0,
          verified_state="verified"), "verified_state 'verified' needs runtime_outcome 'completed'"),
    (dict(outcome="unknown", runtime_outcome="ended_unobserved", end_evidence="session_end", end_exact=0,
          tokens_source="transcript"), "needs an observed end"),
    (dict(outcome="unknown", runtime_outcome="unknown", end_evidence="operator", end_exact=0,
          tokens_source="transcript"), "needs an observed end"),
])
def test_the_ledger_refuses_a_row_that_says_more_than_its_evidence(state_root, claim, why):
    """The rule does not rest on every caller getting it right. A row that says a
    Run completed without a delivered result or a confirmed stop is refused when
    it is written, as is an `ok` that the runtime did not show completing."""
    from metaensemble.lib.ledger import Run

    ledger = Ledger(db_path=state_root / "department.db")
    try:
        with pytest.raises(ValueError, match=why):
            ledger.append_run(Run(
                run_id="run-claim", executor_id="exec-1", task_id="task-001", model="sonnet",
                tokens_in=1, tokens_out=1, window_id="2026-05-19T07",
                started_ts="2026-05-19T07:00:00+00:00", ended_ts="2026-05-19T07:30:00+00:00", **claim,
            ))
    finally:
        ledger.close()
    assert _rows(state_root) == []


def test_the_ledger_accepts_the_rows_the_rules_produce(state_root):
    from metaensemble.lib.ledger import Run

    good = [
        dict(outcome="ok", runtime_outcome="completed", end_evidence="tool_result", end_exact=1),
        dict(outcome="partial", runtime_outcome="completed", end_evidence="subagent_stop", end_exact=1),
        dict(outcome="failed", runtime_outcome="failed", end_evidence="tool_failure", end_exact=1),
        dict(outcome="unknown", runtime_outcome="completed", end_evidence="tool_result", end_exact=1),
        dict(outcome="interrupted", runtime_outcome="ended_unobserved", end_evidence="session_end", end_exact=0),
        dict(outcome="unknown", runtime_outcome="unknown", end_evidence="horizon", end_exact=0),
        dict(outcome="ok", runtime_outcome="completed", end_evidence="subagent_stop", end_exact=1,
             tokens_source="transcript", verified_state="verified"),
        dict(outcome="unknown", runtime_outcome="ended_unobserved", end_evidence="not_listed", end_exact=0,
             tokens_source="transcript_partial", verified_state="not_run", reported_outcome="ok"),
        # A Run recorded before the evidence was stored names none, and is taken as it is.
        dict(outcome="ok"),
    ]
    ledger = Ledger(db_path=state_root / "department.db")
    try:
        for index, claim in enumerate(good):
            assert ledger.append_run(Run(
                run_id=f"run-{index}", executor_id="exec-1", task_id="task-001", model="sonnet",
                tokens_in=1, tokens_out=1, window_id="2026-05-19T07",
                started_ts="2026-05-19T07:00:00+00:00", ended_ts="2026-05-19T07:30:00+00:00", **claim,
            ))
    finally:
        ledger.close()
    assert len(_rows(state_root)) == len(good)


def test_the_ledger_refuses_a_token_label_nobody_can_read(state_root):
    """A figure has to say what it is. A row whose label is not one of the four
    is refused, so no writer can store a total under a name that means nothing."""
    from metaensemble.lib.ledger import Run, tokens_are

    assert [tokens_are(source) for source in (
        "transcript", "transcript_partial", "result_last_request", "estimate", None, "",
    )] == ["whole_run", "floor", "floor", "estimate", None, None]

    ledger = Ledger(db_path=state_root / "department.db")
    try:
        for label in ("transcript_plus_last_request", "exact", "whole_run"):
            with pytest.raises(ValueError, match="tokens_source must be one of"):
                ledger.append_run(Run(
                    run_id=f"run-{label}", executor_id="exec-1", task_id="task-001", model="sonnet",
                    tokens_in=1, tokens_out=1, window_id="2026-05-19T07",
                    started_ts="2026-05-19T07:00:00+00:00", ended_ts="2026-05-19T07:30:00+00:00",
                    outcome="ok", tokens_source=label,
                    runtime_outcome="completed", end_evidence="tool_result", end_exact=1,
                ))
    finally:
        ledger.close()
    assert _rows(state_root) == []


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
