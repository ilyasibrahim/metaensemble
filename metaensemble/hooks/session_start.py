#!/usr/bin/env python3
"""SessionStart hook.

Per ARCHITECTURE.md §8: loads a brief Registry summary into the Coordinator
context, injects the current window status, and verifies state DB integrity.

Stdin: the agent runtime's session-start payload (JSON; we ignore its specifics).
Stdout: a JSON payload containing a `systemMessage` string to inject as context.
Exit: 0 always (this hook never blocks).
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Allow running as a script from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import (  # noqa: E402
    activate,
    current_window_id,
    deactivate,
    emit,
    log_error,
    migration_sql,
    read_input,
)
from metaensemble.lib.config import effective_capacity_tokens, load_budget_config  # noqa: E402
from metaensemble.lib.continuity import token_caveat_line  # noqa: E402
from metaensemble.lib.ledger import Ledger  # noqa: E402
from metaensemble.lib.native_state import (  # noqa: E402
    SevenDayLine,
    WindowReport,
    format_age,
    format_duration,
    load_native_rate_limits,
    resolve_seven_day,
    resolve_window_report,
)
from metaensemble.lib.project import legacy_project_notice  # noqa: E402
from metaensemble.lib.lifecycle import settle_stale  # noqa: E402
from metaensemble.lib.runtime_state import (  # noqa: E402
    get_session_burn,
    get_window_burn as get_runtime_burn,
)


SUMMARY_HEADER = "## MetaEnsemble session start"


def _format_five_hour_line(report: WindowReport, five_h_window) -> str:
    """Render the 5-hour window line, branching on `report.kind`.

    `five_h_window` is `native.five_hour` (passed so the `live_plan` arm
    can append the time-until-reset suffix; the other arms do not use it).
    """
    if report.kind == "live_plan":
        suffix = ""
        if five_h_window is not None:
            remaining = format_duration(five_h_window.time_until_reset())
            if remaining:
                suffix = f" ({remaining} left)"
        return f"- 5-hour window: {report.pct_used:.0f}% of plan used{suffix}"
    if report.kind == "last_observed_plan":
        age_str = format_age(report.snapshot_age_seconds)
        return (
            f"- 5-hour window: live usage unavailable; last runtime "
            f"snapshot was {report.last_observed_pct:.0f}%, "
            f"{age_str} old, from a previous window"
        )
    if report.kind == "project_fallback":
        return (
            f"- 5-hour window (project burn): {report.pct_used:.0f}% of "
            f"{report.capacity_tokens:,} fallback capacity — "
            "plan-wide usage unavailable"
        )
    # kind == "unavailable"
    return "- 5-hour window: plan usage unavailable until statusline refreshes"


def _format_seven_day_line(seven_line: SevenDayLine, seven_d_window) -> str | None:
    """Render the 7-day window line, or return None to omit it.

    `seven_d_window` is `native.seven_day` (used only for the
    time-until-reset suffix on `live_plan`).
    """
    if seven_line.kind == "unavailable":
        return None
    if seven_line.kind == "live_plan":
        suffix = ""
        if seven_d_window is not None:
            remaining = format_duration(seven_d_window.time_until_reset())
            if remaining:
                suffix = f" ({remaining} left)"
        return f"- 7-day window: {seven_line.pct_used:.0f}% of plan used{suffix}"
    # kind == "last_observed_plan"
    age_str = format_age(seven_line.snapshot_age_seconds)
    return (
        f"- 7-day window: live usage unavailable; last runtime "
        f"snapshot was {seven_line.last_observed_pct:.0f}%, {age_str} old"
    )


def _format_summary(
    *,
    window_id: str,
    recent_runs: int | None,
    active_executors: int | None,
    reconciled_count: int,
    report: WindowReport,
    seven_line: SevenDayLine,
    native,                       # NativeRateLimits | None
    session_main_tokens: int,
    session_me_tokens: int,
    notice: str | None = None,
    unresolved_count: int = 0,
    oldest_unresolved: timedelta | None = None,
    token_note: str | None = None,  # the reported figure holds floors or estimates
) -> str:
    """Render the session-start block.

    `recent_runs` and `active_executors` are None outside an adopted project:
    the plan-usage lines are user-level telemetry and are shown everywhere,
    while the project lines need a Ledger and are left out.
    """
    five_h = native.five_hour if native is not None else None
    seven_d = native.seven_day if native is not None else None

    lines = [
        f"{SUMMARY_HEADER}",
        f"- Current window: `{window_id}`",
        _format_five_hour_line(report, five_h),
    ]
    seven_line_str = _format_seven_day_line(seven_line, seven_d)
    if seven_line_str:
        lines.append(seven_line_str)
    session_total = session_main_tokens + session_me_tokens
    lines.append(
        f"- This session so far: {session_total:,} tokens "
        f"(main agent: {session_main_tokens:,}, MetaEnsemble: {session_me_tokens:,})"
    )
    if recent_runs is not None:
        lines.append(f"- Runs in last 24h: {recent_runs}")
    if active_executors is not None:
        lines.append(f"- Active Executors (last 7 days): {active_executors}")
    if report.note:
        lines.append(f"- Note: {report.note}")
    if token_note:
        lines.append(f"- {token_note}")
    if notice:
        lines.append(f"- {notice}")
    if reconciled_count:
        lines.append(
            f"- Closed {reconciled_count} Run record(s) left by earlier sessions as `unknown`: "
            "nothing showed how they ended within the retention horizon"
        )
    if unresolved_count:
        age = f", oldest {format_age(oldest_unresolved.total_seconds())}" if oldest_unresolved else ""
        lines.append(
            f"- Unresolved Runs from earlier sessions: {unresolved_count}{age} "
            "(not confirmed to have ended; if you know they are over, "
            "`metaensemble reconcile` closes their records as `unknown`)"
        )
    return "\n".join(lines) + "\n"


def _telemetry_only(payload: dict, session_id: str) -> str:
    """The session-start block for a folder that has not adopted the framework.

    Plan usage is user-level telemetry. Nothing here opens, creates or reads a
    project Ledger.
    """
    window_id = current_window_id()
    runtime_burn = get_runtime_burn(window_id=window_id)
    used = runtime_burn.input_tokens + runtime_burn.output_tokens
    config = load_budget_config()
    capacity = effective_capacity_tokens(config)
    native = load_native_rate_limits()
    session_burn = get_session_burn(session_id, window_id=window_id) if session_id else None
    session_main = (
        session_burn.input_tokens + session_burn.output_tokens if session_burn else 0
    )
    return _format_summary(
        window_id=window_id,
        recent_runs=None,
        active_executors=None,
        reconciled_count=0,
        report=resolve_window_report(used, capacity, native),
        seven_line=resolve_seven_day(native),
        native=native,
        session_main_tokens=session_main,
        session_me_tokens=0,
        notice=legacy_project_notice(payload),
    )


def run() -> int:
    payload = read_input() or {}
    session_id = payload.get("session_id") or ""
    ctx = activate(payload)

    try:
        if ctx is None:
            # Not an adopted project: show plan usage, write nothing.
            emit({"continue": True, "systemMessage": _telemetry_only(payload, session_id)})
            return 0

        ledger = Ledger(db_path=ctx.db_path)
        # Idempotent: if the migration already ran, this is a no-op.
        ledger.initialize(migration_sql())

        # Look at what earlier sessions left pending. Another session starting
        # shows nothing about their Runs, whether or not they were seen to
        # stop, so they stay pending. Only a record past the retention horizon
        # is closed here, as `unknown`: age is not evidence that a Run ended.
        reconciled, unresolved = settle_stale(ctx.state_dir, current_session=session_id)
        oldest = None
        now = datetime.now(timezone.utc)
        for item in unresolved:
            try:
                started = datetime.fromisoformat(item.started_ts)
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if oldest is None or now - started > oldest:
                oldest = now - started

        window_id = current_window_id()
        ledger_burn = ledger.get_window_burn(window_id)
        ledger_used = ledger_burn.total_tokens_in + ledger_burn.total_tokens_out
        runtime_burn = get_runtime_burn(window_id=window_id)
        runtime_used = runtime_burn.input_tokens + runtime_burn.output_tokens
        used = max(runtime_used, ledger_used)

        config = load_budget_config(project_path=ctx.root / ".metaensemble" / "budgets.yaml")
        capacity = effective_capacity_tokens(config)
        native = load_native_rate_limits()
        report = resolve_window_report(used, capacity, native)
        seven_line = resolve_seven_day(native)

        # Window-scoped: only count tokens already burned in the current
        # 5h bucket. A truly-fresh session reads zero; a resumed session
        # whose prior turns are in this same bucket reads its prior burn.
        session_burn = (
            get_session_burn(session_id, window_id=window_id) if session_id else None
        )
        session_main = (
            session_burn.input_tokens + session_burn.output_tokens
            if session_burn else 0
        )

        since_24h = datetime.now(timezone.utc) - timedelta(hours=24)
        since_7d = datetime.now(timezone.utc) - timedelta(days=7)
        recent = ledger.get_recent_runs(limit=200, since=since_24h)
        active = ledger.get_active_executors(since=since_7d, limit=200)
        # A session that is resumed has Runs of its own already. A Run names
        # the session that dispatched it.
        session_me = sum(
            r.tokens_in + r.tokens_out for r in recent
            if session_id and r.session_id == session_id and r.window_id == window_id
        )
        # A figure from the Ledger can hold floors and estimates. The block
        # shows one when this session has a share, and when the project's
        # figure is the Ledger's because that is the larger one.
        token_note = (
            token_caveat_line(ledger_burn.floor_runs, ledger_burn.estimated_runs)
            if session_me > 0 or (ledger_used > 0 and ledger_used >= runtime_used) else None
        )

        summary = _format_summary(
            window_id=window_id,
            recent_runs=len(recent),
            active_executors=len(active),
            reconciled_count=len(reconciled),
            report=report,
            seven_line=seven_line,
            native=native,
            session_main_tokens=session_main,
            session_me_tokens=session_me,
            unresolved_count=len(unresolved),
            oldest_unresolved=oldest,
            token_note=token_note,
        )
        emit({"continue": True, "systemMessage": summary})
        ledger.close()
        return 0
    except Exception as exc:
        log_error("session-start-failed", str(exc))
        emit({"continue": True, "systemMessage": f"{SUMMARY_HEADER}\n(state unavailable)\n"})
        return 0
    finally:
        deactivate()


if __name__ == "__main__":
    sys.exit(run())
