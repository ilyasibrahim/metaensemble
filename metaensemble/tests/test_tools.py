"""Functional tests for the Principal-facing CLI tools."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from metaensemble.lib.ids import make_alias, uuid7
from metaensemble.lib.ledger import Executor, Ledger, Run


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MIGRATION_PATH = REPO_ROOT / "metaensemble" / "state" / "migrations" / "001_init.sql"


def _invoke_module(module: str, state_root: Path, *args: str) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["METAENSEMBLE_STATE_DIR"] = str(state_root)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", module, *args],
        capture_output=True, text=True, env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _seed(state_root: Path, runs: int = 3) -> tuple[str, str]:
    state_root.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(
        db_path=state_root / "department.db",
        jsonl_path=state_root / "runs.jsonl",
    )
    ledger.initialize(MIGRATION_PATH.read_text())
    now = datetime.now(timezone.utc).isoformat()
    ledger._conn.execute(
        "INSERT INTO roles (role_id, version, spec_path, model_tier, created_ts) "
        "VALUES (?, ?, ?, ?, ?)",
        ("backend", "1.0.0", "roles/backend.md", "sonnet", now),
    )
    executor_id = str(uuid7())
    alias = make_alias("be", uuid7())
    ledger.upsert_executor(Executor(
        executor_id=executor_id, alias=alias, role_id="backend",
        parent_executor_id=None, created_ts=now, last_seen_ts=now,
        status="active",
    ))
    ledger._conn.execute(
        "INSERT INTO tasks (task_id, task_type, status, created_ts) VALUES (?, ?, ?, ?)",
        ("test-task", "test", "open", now),
    )
    from metaensemble.hooks._common import current_window_id
    window_id = current_window_id()
    for _ in range(runs):
        ledger.append_run(Run(
            run_id=str(uuid7()),
            executor_id=executor_id, task_id="test-task",
            model="sonnet", tokens_in=200, tokens_out=100,
            window_id=window_id,
            started_ts=now, ended_ts=now, outcome="ok",
        ))
    ledger.close()
    return executor_id, alias


@pytest.fixture
def state_root(tmp_path):
    return tmp_path / "state"


def test_limits_tool_reports_current_burn(state_root):
    """The limits display separates plan-wide %, project-scope tokens,
    Ledger Runs, and cache tokens into distinct rows so the Principal
    cannot confuse plan-scope numbers with project-scope ones.
    """
    _seed(state_root, runs=2)
    code, out, _ = _invoke_module("metaensemble.tools.limits", state_root)
    assert code == 0
    assert "Window" in out
    assert "Ledger" in out
    assert "Plan 5h" in out
    assert "Project" in out
    assert "Cache" in out


def test_standup_tool_reports_recent_activity(state_root):
    _seed(state_root, runs=5)
    code, out, _ = _invoke_module("metaensemble.tools.standup", state_root)
    assert code == 0
    assert "Standup" in out
    assert "Last 24 hours" in out


def test_executors_tool_lists_active_executors(state_root):
    _, alias = _seed(state_root, runs=1)
    code, out, _ = _invoke_module("metaensemble.tools.executors", state_root)
    assert code == 0
    assert alias in out
    assert "backend" in out


def test_executors_tool_handles_empty_ledger(state_root):
    state_root.mkdir(parents=True, exist_ok=True)
    code, out, _ = _invoke_module("metaensemble.tools.executors", state_root)
    assert code == 0
    assert "no Executors" in out


def test_ledger_recent_subcommand(state_root):
    _seed(state_root, runs=3)
    code, out, _ = _invoke_module("metaensemble.tools.ledger", state_root, "recent", "--limit", "10")
    assert code == 0
    assert "Recent runs" in out


def test_ledger_by_executor_with_alias(state_root):
    _, alias = _seed(state_root, runs=2)
    code, out, _ = _invoke_module("metaensemble.tools.ledger", state_root, "by-executor", alias)
    assert code == 0
    assert alias in out


def test_ledger_by_task_subcommand(state_root):
    _seed(state_root, runs=2)
    code, out, _ = _invoke_module("metaensemble.tools.ledger", state_root, "by-task", "test-task")
    assert code == 0
    assert "test-task" in out


def test_perf_tool_with_no_runs(state_root):
    state_root.mkdir(parents=True, exist_ok=True)
    code, out, _ = _invoke_module("metaensemble.tools.perf", state_root)
    assert code == 0
    assert "Performance" in out


def test_perf_excludes_stale_reconciled_sidecars_from_latency(state_root):
    state_root.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(
        db_path=state_root / "department.db",
        jsonl_path=state_root / "runs.jsonl",
    )
    ledger.initialize(MIGRATION_PATH.read_text())
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    ledger._conn.execute(
        "INSERT INTO roles (role_id, version, spec_path, model_tier, created_ts) "
        "VALUES (?, ?, ?, ?, ?)",
        ("backend", "1.0.0", "roles/backend.md", "sonnet", now),
    )
    executor_id = str(uuid7())
    ledger.upsert_executor(Executor(
        executor_id=executor_id,
        alias=make_alias("be", uuid7()),
        role_id="backend",
        parent_executor_id=None,
        created_ts=now,
        last_seen_ts=now,
        status="active",
    ))
    ledger._conn.execute(
        "INSERT INTO tasks (task_id, task_type, status, created_ts) VALUES (?, ?, ?, ?)",
        ("test-task", "test", "open", now),
    )
    from metaensemble.hooks._common import current_window_id
    ledger.append_run(Run(
        run_id=str(uuid7()),
        executor_id=executor_id,
        task_id="test-task",
        model="sonnet",
        tokens_in=100,
        tokens_out=50,
        window_id=current_window_id(),
        started_ts=(now_dt - timedelta(seconds=30)).isoformat(),
        ended_ts=now,
        outcome="ok",
    ))
    ledger.append_run(Run(
        run_id=str(uuid7()),
        executor_id=executor_id,
        task_id="test-task",
        model="sonnet",
        tokens_in=100,
        tokens_out=0,
        window_id=current_window_id(),
        started_ts=(now_dt - timedelta(days=2)).isoformat(),
        ended_ts=now,
        outcome="failed",
        failure_reason="interrupted: stale sidecar reconciled by metaensemble",
    ))
    ledger.close()

    code, out, _ = _invoke_module("metaensemble.tools.perf", state_root)
    assert code == 0
    assert "p50 30000ms" in out
    assert "1 Run(s) whose end was not observed are left out of the latency figures" in out
    assert "172800" not in out


# --- Reported, verified, pending -------------------------------------------


def _seed_mixed(state_root: Path) -> str:
    """One verified success, one reported success, one Run whose end was not
    seen (closed three days after it started), and one dispatch still pending."""
    import json

    state_root.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(db_path=state_root / "department.db")
    ledger.initialize(MIGRATION_PATH.read_text())
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    ledger.ensure_role(role_id="backend", version="1.0.0", spec_path="roles/backend.md", model_tier="sonnet")
    executor_id = str(uuid7())
    alias = make_alias("be", uuid7())
    ledger.upsert_executor(Executor(
        executor_id=executor_id, alias=alias, role_id="backend", parent_executor_id=None,
        created_ts=now, last_seen_ts=now, status="active",
    ))
    ledger.ensure_task(task_id="test-task", task_type="test", status="open")
    from metaensemble.hooks._common import current_window_id

    def run(outcome: str, *, started: datetime, ended: datetime, **more) -> None:
        ledger.append_run(Run(
            run_id=str(uuid7()), executor_id=executor_id, task_id="test-task", model="sonnet",
            tokens_in=200, tokens_out=100, window_id=current_window_id(),
            started_ts=started.isoformat(), ended_ts=ended.isoformat(), outcome=outcome, **more,
        ))

    run("ok", started=now_dt - timedelta(minutes=30), ended=now_dt - timedelta(minutes=29),
        reported_outcome="ok", runtime_outcome="completed", verified_state="verified",
        end_evidence="tool_result", end_exact=1)
    run("ok", started=now_dt - timedelta(minutes=20), ended=now_dt - timedelta(minutes=18),
        reported_outcome="ok", runtime_outcome="completed", verified_state="not_run",
        end_evidence="tool_result", end_exact=1)
    run("unknown", started=now_dt - timedelta(days=3), ended=now_dt - timedelta(minutes=5),
        runtime_outcome="unknown", verified_state="not_run", end_evidence="horizon", end_exact=0,
        failure_reason="the record was closed at the retention horizon; nothing showed whether or how the Run ended")
    ledger.close()

    pending = state_root / "pending"
    pending.mkdir()
    (pending / "run-pending.json").write_text(json.dumps({
        "run_id": "run-pending", "session_id": "sess-1", "executor_id": executor_id, "task_id": "test-task",
        "role_id": "backend", "model_tier": "sonnet", "started_ts": now, "window_id": current_window_id(),
        "estimated_tokens_in": 10,
    }))
    return alias


def test_recent_runs_tell_reported_success_from_verified(state_root):
    _seed_mixed(state_root)
    code, out, _ = _invoke_module("metaensemble.tools.ledger", state_root, "recent")
    assert code == 0
    assert "| ok (verified) |" in out and "| ok (reported) |" in out and "| unknown |" in out
    assert "the agent reported success and no check verified it" in out
    assert "1 Run(s) dispatched and not yet recorded" in out


def test_a_ledger_of_verified_runs_needs_no_legend(state_root):
    _seed(state_root, runs=1)
    with_reported = _invoke_module("metaensemble.tools.ledger", state_root, "recent")[1]
    assert "no check verified it" in with_reported      # a Run with no verified state is as reported

    ledger = Ledger(db_path=state_root / "department.db")
    ledger._conn.execute("UPDATE runs SET verified_state = 'verified'")
    ledger._conn.commit()
    ledger.close()
    all_verified = _invoke_module("metaensemble.tools.ledger", state_root, "recent")[1]
    assert "ok (verified)" in all_verified and "no check verified it" not in all_verified


def test_executors_standup_and_stats_say_how_far_runs_were_verified(state_root):
    alias = _seed_mixed(state_root)

    executors = _invoke_module("metaensemble.tools.executors", state_root)[1]
    assert alias in executors and "(unknown)" in executors      # its most recently ended Run

    standup = _invoke_module("metaensemble.tools.standup", state_root)[1]
    assert "- Runs recorded: 3" in standup
    assert "By outcome: " in standup and "ok (verified) 1" in standup and "ok (reported) 1" in standup
    assert "- Pending: 1 Run(s) dispatched and not yet recorded" in standup

    stats = _invoke_module("metaensemble.tools.stats", state_root)[1]
    assert "Of the 2 `ok` Run(s): 1 verified by the quality gate, 1 as reported" in stats


# --- What a token figure is, and a report nothing confirmed ----------------


def _seed_labelled(state_root: Path) -> str:
    """Four Runs in the current window, 200 in and 100 out each: a whole-Run
    figure; a floor on a Run closed after a stop that nothing confirmed; a
    floor from a result alone, on a failed Run; and an estimate."""
    state_root.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(db_path=state_root / "department.db")
    ledger.initialize(MIGRATION_PATH.read_text())
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    ledger.ensure_role(role_id="backend", version="1.0.0", spec_path="roles/backend.md", model_tier="sonnet")
    executor_id = str(uuid7())
    alias = make_alias("be", uuid7())
    ledger.upsert_executor(Executor(
        executor_id=executor_id, alias=alias, role_id="backend", parent_executor_id=None,
        created_ts=now, last_seen_ts=now, status="active",
    ))
    ledger.ensure_task(task_id="test-task", task_type="test", status="open")
    from metaensemble.hooks._common import current_window_id

    def run(outcome: str, minutes_ago: int, **more) -> None:
        ended = now_dt - timedelta(minutes=minutes_ago)
        ledger.append_run(Run(
            run_id=str(uuid7()), executor_id=executor_id, task_id="test-task", model="sonnet",
            tokens_in=200, tokens_out=100, window_id=current_window_id(),
            started_ts=(ended - timedelta(minutes=1)).isoformat(), ended_ts=ended.isoformat(),
            outcome=outcome, **more,
        ))

    run("ok", 40, reported_outcome="ok", runtime_outcome="completed", verified_state="verified",
        end_evidence="tool_result", end_exact=1, tokens_source="transcript")
    run("unknown", 30, reported_outcome="ok", runtime_outcome="ended_unobserved", verified_state="not_run",
        end_evidence="session_end", end_exact=0, tokens_source="transcript_partial",
        failure_reason="the session ended; the Run was seen to stop, and nothing confirmed that the stop was its end")
    run("failed", 20, reported_outcome="failed", runtime_outcome="completed", verified_state="not_run",
        end_evidence="tool_result", end_exact=1, tokens_source="result_last_request")
    run("ok", 10, reported_outcome="ok", runtime_outcome="completed", verified_state="verified",
        end_evidence="tool_result", end_exact=1, tokens_source="estimate")
    ledger.close()
    return alias


def test_recent_runs_mark_a_floor_an_estimate_and_a_report_nothing_confirmed(state_root):
    """A figure that is not the whole Run is marked where it is shown, and a
    Run that was not seen to end is shown with what it claimed, as a claim."""
    _seed_labelled(state_root)
    code, out, _ = _invoke_module("metaensemble.tools.ledger", state_root, "recent")
    assert code == 0
    rows = [line for line in out.splitlines() if line.startswith("| `")]
    assert [row.split("|")[5].strip() for row in rows] == [
        "~ 200 / 100", "≥ 200 / 100", "≥ 200 / 100", "200 / 100",
    ]
    assert "| unknown (reported ok) |" in out
    assert "| unknown |" not in out
    assert "nothing confirmed that its work ended there" in out
    assert "`≥`: at least this much" in out
    # A floor has three causes, and the note names all of them.
    assert "did not show its last message, the Run's end was not seen, or only its final request" in out
    assert "`~`: estimated from the length of the text" in out


def test_a_table_of_unmarked_figures_carries_no_notes_about_marks(state_root):
    """Runs recorded before the label existed say nothing about their figures,
    and are shown as they are."""
    _seed(state_root, runs=2)
    out = _invoke_module("metaensemble.tools.ledger", state_root, "recent")[1]
    assert "≥" not in out and "~" not in out
    assert "at least this much" not in out and "estimated from" not in out
    assert "nothing confirmed" not in out


def test_a_total_that_holds_floors_says_so_wherever_it_is_shown(state_root):
    from metaensemble.hooks._common import current_window_id

    alias = _seed_labelled(state_root)
    caveat = "at least: 2 Run(s) counted at a floor; 1 Run(s) estimated"

    window = _invoke_module("metaensemble.tools.ledger", state_root, "window", current_window_id())[1]
    assert "- Total: 1,200" in window
    assert f"- Token figures: {caveat}" in window

    limits = _invoke_module("metaensemble.tools.limits", state_root)[1]
    assert f"| dispatched Runs only; {caveat} |" in limits

    standup = _invoke_module("metaensemble.tools.standup", state_root)[1]
    assert f"across 4 dispatched Run(s) ({caveat})" in standup
    assert "`≥` at least this much, a Run was counted at a floor" in standup
    assert f"`{alias}` — ≥ 1,200 tokens" in standup
    assert "unknown (reported ok) 1" in standup

    stats = _invoke_module("metaensemble.tools.stats", state_root)[1]
    assert f"(dispatched Runs only; {caveat})" in stats

    perf = _invoke_module("metaensemble.tools.perf", state_root)[1]
    assert "- Failed-run waste: 1 run(s), 200 tokens_in + 100 tokens_out (at least: 1 Run(s) counted at a floor)" in perf

    executors = _invoke_module("metaensemble.tools.executors", state_root)[1]
    assert alias in executors


def test_a_total_of_whole_run_figures_carries_no_caveat(state_root):
    from metaensemble.hooks._common import current_window_id

    alias, _ = _seed(state_root, runs=2)
    window = _invoke_module("metaensemble.tools.ledger", state_root, "window", current_window_id())[1]
    assert "Token figures:" not in window
    for module in ("limits", "standup", "stats", "perf"):
        out = _invoke_module(f"metaensemble.tools.{module}", state_root)[1]
        assert "at least" not in out and "estimated" not in out, module


def test_perf_leaves_out_runs_whose_end_was_not_observed(state_root):
    """Three days between start and "ended by" is not a three-day Run."""
    _seed_mixed(state_root)
    code, out, _ = _invoke_module("metaensemble.tools.perf", state_root)
    assert code == 0
    assert "1 Run(s) whose end was not observed are left out of the latency figures" in out
    assert "Of the 2 `ok` Run(s): 1 verified by the quality gate, 1 as reported" in out
    latency = next(line for line in out.splitlines() if line.startswith("- Latency: p50"))
    p95_ms = float(latency.split("p95 ")[1].split("ms")[0])
    assert p95_ms <= 3 * 60 * 1000, latency
