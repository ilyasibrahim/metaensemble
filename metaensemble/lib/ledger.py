"""Ledger access for MetaEnsemble.

All Ledger reads go through named functions in this module. Ad-hoc SQL
elsewhere is forbidden by PERFORMANCE.md §3 R1. Each query function declares
its complexity bound and the index it depends on.

State file: `.metaensemble/state/department.db` (SQLite, write-ahead log).

The Ledger is append-only: a Run row is inserted once and never updated.
There is one store. To copy Runs out, use `export_runs`. To protect the whole
database, including Executors, Roles and Tasks, use `metaensemble backup`,
which goes through SQLite's own backup interface.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Iterator


# --- Stable Ledger literals ----------------------------------------------


OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_PARTIAL = "partial"
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_BUDGET_EXCEEDED = "budget_exceeded"
OUTCOME_RECORDING_FAILED = "recording_failed"
# The Run is over and nothing observed says how it ended. Never used as a
# stand-in for "interrupted", which needs the session to have been seen to end.
OUTCOME_UNKNOWN = "unknown"

ALLOWED_RUN_OUTCOMES = frozenset({
    OUTCOME_OK,
    OUTCOME_FAILED,
    OUTCOME_PARTIAL,
    OUTCOME_INTERRUPTED,
    OUTCOME_BUDGET_EXCEEDED,
    OUTCOME_RECORDING_FAILED,
    OUTCOME_UNKNOWN,
})

# What the runtime established about a Run, kept apart from what the agent
# reported (`reported_outcome`) and from what a check verified (`verified_state`).
RUNTIME_COMPLETED = "completed"            # a result was delivered, or a stop was confirmed
RUNTIME_FAILED = "failed"                  # the runtime reported an error
RUNTIME_ENDED_UNOBSERVED = "ended_unobserved"  # the runtime showed it was over; nothing says how it ended
RUNTIME_UNKNOWN = "unknown"                # nothing shows it ended: a person or the horizon closed the record

# Which observation closed a Run (`runs.end_evidence`).
END_TOOL_RESULT = "tool_result"          # the dispatch's own result arrived
END_TOOL_FAILURE = "tool_failure"        # the runtime reported the dispatch failed
END_SUBAGENT_STOP = "subagent_stop"      # a stop was observed and the runtime no longer lists the agent
END_NOT_LISTED = "not_listed"            # the runtime no longer lists the agent; no stop confirmed as its end
END_TURN_ENDED = "turn_ended"            # the turn ended and the foreground result never arrived
END_SESSION_END = "session_end"          # the session was seen to end
END_HORIZON = "horizon"                  # the record was closed after the retention horizon
END_OPERATOR = "operator"                # the record was closed by `metaensemble reconcile`

# What `ended_ts` is. It depends on the evidence and on nothing else.
ENDED_AT = "ended_at"      # the moment the Run was seen to end
ENDED_BY = "ended_by"      # the moment the runtime showed the Run was over: it ended then or earlier
CLOSED_AT = "closed_at"    # the moment the record was closed: nothing shows the Run had ended by then

_ENDED_TS_IS = {
    END_TOOL_RESULT: ENDED_AT,
    END_TOOL_FAILURE: ENDED_AT,
    END_SUBAGENT_STOP: ENDED_AT,
    END_NOT_LISTED: ENDED_BY,
    END_TURN_ENDED: ENDED_BY,
    END_SESSION_END: ENDED_BY,
    END_HORIZON: CLOSED_AT,
    END_OPERATOR: CLOSED_AT,
}


def ended_ts_is(end_evidence: str | None) -> str | None:
    """What a Run's `ended_ts` means, given the evidence that closed it.

    `ended_at`, `ended_by` or `closed_at`. None for a Run recorded before the
    evidence was stored: nothing says what its end time stands for.
    """
    return _ENDED_TS_IS.get(end_evidence or "")


# Where a Run's token figures came from (`runs.tokens_source`), and so whether
# they are the whole Run, a floor under it, or an estimate.
TOKENS_TRANSCRIPT = "transcript"                  # the agent's own transcript, which shows its last message: the whole Run
TOKENS_TRANSCRIPT_PARTIAL = "transcript_partial"  # the agent's own transcript, not shown to be complete: at least this much
TOKENS_LAST_REQUEST = "result_last_request"       # the final request only, from the result: at least this much
TOKENS_ESTIMATE = "estimate"                      # nothing was reported; estimated from the text

# What a token figure is, given where it came from.
WHOLE_RUN = "whole_run"  # every request of the Run
FLOOR = "floor"          # the Run used at least this much
ESTIMATE = "estimate"    # a guess from the length of the text
_TOKENS_ARE = {
    TOKENS_TRANSCRIPT: WHOLE_RUN,
    TOKENS_TRANSCRIPT_PARTIAL: FLOOR,
    TOKENS_LAST_REQUEST: FLOOR,
    TOKENS_ESTIMATE: ESTIMATE,
}
TOKEN_FLOOR_SOURCES = tuple(source for source, kind in _TOKENS_ARE.items() if kind == FLOOR)


def tokens_are(tokens_source: str | None) -> str | None:
    """What a Run's token figure is, given where it came from.

    `whole_run`, `floor` or `estimate`. None for a Run recorded before the
    source was stored: nothing says what its figure covers.
    """
    return _TOKENS_ARE.get(tokens_source or "")

VERIFIED = "verified"                      # every enabled axis ran and passed
VERIFIED_FAILED = "failed"                 # an axis ran and did not pass
VERIFIED_PARTIAL = "partial"               # nothing failed, but some axes did not run
VERIFIED_NOT_RUN = "not_run"               # no axis ran


# --- Data classes --------------------------------------------------------


@dataclass(frozen=True)
class PostTaskFailedLogEntry:
    """One hook-log entry proving PostToolUse reached MetaEnsemble and failed."""

    ts: str | None
    run_id: str | None
    message: str


@dataclass(frozen=True)
class Run:
    """One execution attempt by one Executor for one Task.

    Fields beyond the 001-schema set are backfilled additively (TEXT
    columns + INTEGER counters with defaults) so existing Ledgers
    migrate without table rebuilds. The provenance fields are populated
    when the runtime exposes the underlying information; the dataclass
    keeps them optional so older Run rows continue to decode cleanly.
    """

    run_id: str
    executor_id: str
    task_id: str
    model: str
    tokens_in: int
    tokens_out: int
    window_id: str
    started_ts: str
    ended_ts: str
    outcome: str
    brief_in_path: str | None = None
    brief_out_path: str | None = None
    deliverable_path: str | None = None
    failure_reason: str | None = None
    quality_state: str | None = None
    quality_findings_json: str | None = None
    # 003_run_provenance additions:
    role_version: str | None = None
    requested_model_tier: str | None = None
    model_source: str | None = None
    deliverable_ref_json: str | None = None
    files_touched_json: str | None = None
    tool_use_json: str | None = None
    review_findings_json: str | None = None
    cache_read_tokens: int = 0
    cache_create_tokens: int = 0
    orchestration_tokens: int = 0
    # 004_lifecycle_evidence additions. Three things are kept apart: what the
    # agent reported, what the runtime established, what a check verified.
    reported_outcome: str | None = None    # ok | partial | failed, from the delivered report
    runtime_outcome: str | None = None     # completed | failed | ended_unobserved | unknown
    verified_state: str | None = None      # verified | failed | partial | not_run
    end_evidence: str | None = None        # which observation closed the Run
    # 1: ended_ts is the observed end. 0: it is not, and `ended_ts_is` says
    # whether it is a time the Run had ended by, or only when the record was closed.
    end_exact: int | None = None
    # transcript | transcript_partial | result_last_request | estimate
    tokens_source: str | None = None
    writer_version: str | None = None      # framework version that wrote the row
    runtime_version: str | None = None     # runtime version that produced the Run
    agent_id: str | None = None            # the runtime's id for the subagent
    session_id: str | None = None          # the session that dispatched it
    tool_use_id: str | None = None         # the runtime's id for the dispatch call itself


_RUN_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(Run))


# --- Decisions ------------------------------------------------------------
#
# A gate brings a matter to the Principal with four numbered options. A
# Decision records which one was chosen. The numbers are the ones shown on the
# gate's own surface, so the two tables below and the option lists in
# `hooks/pre_task.py` and `lib/quality_gate.py` must stay in step.

GATE_COST = "cost"        # raised before a dispatch starts
GATE_QUALITY = "quality"  # raised on a Deliverable, after its Run

CHOICE_PROCEED = "proceed"          # cost 1: let it run at the proposed level
CHOICE_DROP_TIER = "drop_tier"      # cost 2: run it at a lower model tier
CHOICE_REVISE = "revise"            # cost 4: send the Manifest back
CHOICE_ACCEPT = "accept"            # quality 1: take the Deliverable as it is
CHOICE_PEER_REVIEW = "peer_review"  # quality 2: have another Role check it
CHOICE_REDISPATCH = "redispatch"    # quality 3: dispatch again with the findings
CHOICE_SPLIT = "split"              # cost 3 and quality 4: split the work

DECISION_CHOICES: dict[str, dict[int, str]] = {
    GATE_COST: {1: CHOICE_PROCEED, 2: CHOICE_DROP_TIER, 3: CHOICE_SPLIT, 4: CHOICE_REVISE},
    GATE_QUALITY: {1: CHOICE_ACCEPT, 2: CHOICE_PEER_REVIEW, 3: CHOICE_REDISPATCH, 4: CHOICE_SPLIT},
}
DECISION_GATE_STATES = frozenset({"notify", "block"})


def decision_overrides(gate: str, choice: str, gate_state: str) -> bool:
    """True when the choice let through what the gate had held or flagged.

    Cost: letting a held dispatch proceed. A dispatch the gate only flagged
    proceeds by default, so letting it proceed overrides nothing. Quality:
    accepting a flagged Deliverable as it is.
    """
    if gate == GATE_COST:
        return choice == CHOICE_PROCEED and gate_state == "block"
    return choice == CHOICE_ACCEPT


@dataclass(frozen=True)
class Decision:
    """One choice the Principal made at a gate. Written once."""

    decision_id: str
    decided_ts: str
    gate: str
    run_id: str
    option_id: int
    choice: str
    gate_state: str
    gate_reason: str | None = None
    overrode_gate: int = 0
    session_id: str | None = None
    task_id: str | None = None
    manifest_id: str | None = None
    role_id: str | None = None
    note: str | None = None
    writer_version: str | None = None


_DECISION_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(Decision))


def _validate_decision_for_persistence(decision: Decision) -> None:
    """Refuse a Decision row that does not say what a gate surface offered."""
    errors: list[str] = []
    for name in ("decision_id", "decided_ts", "run_id"):
        value = getattr(decision, name)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{name} must be a non-empty string")
    choices = DECISION_CHOICES.get(decision.gate)
    if choices is None:
        errors.append(f"gate must be one of {sorted(DECISION_CHOICES)}, got {decision.gate!r}")
    elif choices.get(decision.option_id) != decision.choice:
        errors.append(
            f"option {decision.option_id!r} of the {decision.gate} gate is "
            f"{choices.get(decision.option_id)!r}, not {decision.choice!r}"
        )
    if decision.gate_state not in DECISION_GATE_STATES:
        errors.append(
            f"gate_state must be one of {sorted(DECISION_GATE_STATES)}, got {decision.gate_state!r}: "
            "a gate that raised nothing asked for no decision"
        )
    elif choices is not None and decision.overrode_gate != int(
        decision_overrides(decision.gate, decision.choice, decision.gate_state)
    ):
        errors.append("overrode_gate does not follow from the gate, the choice and the gate's state")
    if errors:
        raise ValueError("invalid Decision for Ledger persistence: " + "; ".join(errors))


def _parse_iso_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def read_post_task_failed_log_entries(
    log_path: Path,
    *,
    since: datetime | None = None,
) -> list[PostTaskFailedLogEntry]:
    """Read `post-task-failed` hook-log entries.

    Malformed log lines are ignored. Entries with an unparseable timestamp are
    kept when `since` is supplied because they are still actionable evidence.
    """
    if not log_path.exists():
        return []
    out: list[PostTaskFailedLogEntry] = []
    try:
        lines = log_path.read_text().splitlines()
    except OSError:
        return []
    cutoff = since.astimezone(timezone.utc) if since else None
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("kind") != "post-task-failed":
            continue
        ts_raw = record.get("ts")
        ts_dt = _parse_iso_datetime(ts_raw)
        if cutoff is not None and ts_dt is not None and ts_dt < cutoff:
            continue
        context = record.get("context")
        run_id = context.get("run_id") if isinstance(context, dict) else None
        message = record.get("message")
        out.append(PostTaskFailedLogEntry(
            ts=ts_raw if isinstance(ts_raw, str) else None,
            run_id=run_id if isinstance(run_id, str) and run_id else None,
            message=message if isinstance(message, str) else str(message or ""),
        ))
    return out


def recording_failure_reason(entry: PostTaskFailedLogEntry) -> str:
    """Stable failure_reason for rows whose recording pipeline failed."""
    message = entry.message.strip()
    if len(message) > 500:
        message = message[:497] + "..."
    if entry.ts and message:
        return f"post-task recording failed at {entry.ts}: {message}"
    if message:
        return f"post-task recording failed: {message}"
    return "post-task recording failed"


@dataclass(frozen=True)
class Executor:
    """A live, addressable instance of a Role."""

    executor_id: str
    alias: str
    role_id: str
    parent_executor_id: str | None
    created_ts: str
    last_seen_ts: str
    status: str


@dataclass(frozen=True)
class Role:
    """A registered Role specification."""

    role_id: str
    version: str
    spec_path: str
    model_tier: str
    created_ts: str


@dataclass(frozen=True)
class WindowSummary:
    """Aggregate token burn for a 5-hour window."""

    window_id: str
    total_runs: int
    total_tokens_in: int
    total_tokens_out: int
    # Runs in the totals whose figure is not the whole Run. With any of the
    # first kind the totals are a floor too.
    floor_runs: int = 0
    estimated_runs: int = 0


@dataclass(frozen=True)
class ExecutorRunCount:
    """Run tally for one Executor, joined to its alias and Role."""

    alias: str
    role_id: str
    run_count: int


_REQUIRED_TEXT_RUN_FIELDS = (
    "run_id", "executor_id", "task_id", "model", "window_id",
    "started_ts", "ended_ts", "outcome",
)
_OPTIONAL_TEXT_RUN_FIELDS = (
    "brief_in_path", "brief_out_path", "deliverable_path", "failure_reason",
    "quality_state", "role_version", "requested_model_tier", "model_source",
    "reported_outcome", "runtime_outcome", "verified_state", "end_evidence",
    "tokens_source", "writer_version", "runtime_version", "agent_id", "session_id", "tool_use_id",
)
_JSON_TEXT_RUN_FIELDS = (
    "quality_findings_json", "deliverable_ref_json", "files_touched_json",
    "tool_use_json", "review_findings_json",
)
_INTEGER_RUN_FIELDS = (
    "tokens_in", "tokens_out", "cache_read_tokens", "cache_create_tokens",
    "orchestration_tokens",
)


# The only observations that show a Run completed.
_SHOWS_COMPLETION = frozenset({END_TOOL_RESULT, END_SUBAGENT_STOP})


def _says_more_than_its_evidence(run: Run) -> list[str]:
    """Ways a Run row claims more than the observation that closed it supports.

    Checked for every row, whoever wrote it, so that no path can record a
    completion on the strength of a report alone:

    - a row that says what the runtime established, what its end time is, or
      what its token figure is, has to name the observation it rests on;
    - `completed` needs a delivered result or a confirmed stop;
    - an `ok` or `partial` headline needs `completed`;
    - a check result needs `completed`: a check of a Run that was not shown
      to complete is not a check of what it left behind;
    - `end_exact` is 1 exactly when the evidence gives the observed end;
    - a whole-Run token figure needs an observed end: until then nothing
      shows that the agent's transcript is all there will be.

    A row from before the evidence was stored makes none of these claims and
    is taken as it is.
    """
    if run.end_evidence is None:
        claims = [
            name for name in ("runtime_outcome", "end_exact", "tokens_source")
            if getattr(run, name) is not None
        ]
        if claims:
            return [f"{', '.join(claims)} set on a row that names no end_evidence"]
        return []
    if run.end_evidence not in _ENDED_TS_IS:
        return [f"end_evidence must be one of {sorted(_ENDED_TS_IS)}, got {run.end_evidence!r}"]
    errors: list[str] = []
    if run.runtime_outcome == RUNTIME_COMPLETED and run.end_evidence not in _SHOWS_COMPLETION:
        errors.append(
            f"runtime_outcome 'completed' needs a delivered result or a confirmed stop, not {run.end_evidence!r}"
        )
    if run.outcome in (OUTCOME_OK, OUTCOME_PARTIAL) and run.runtime_outcome != RUNTIME_COMPLETED:
        errors.append(
            f"outcome {run.outcome!r} needs runtime_outcome 'completed', got {run.runtime_outcome!r}"
        )
    if run.verified_state not in (None, VERIFIED_NOT_RUN) and run.runtime_outcome != RUNTIME_COMPLETED:
        errors.append(
            f"verified_state {run.verified_state!r} needs runtime_outcome 'completed', got {run.runtime_outcome!r}"
        )
    seen_to_end = ended_ts_is(run.end_evidence) == ENDED_AT
    exact = 1 if seen_to_end else 0
    if run.end_exact is not None and run.end_exact != exact:
        errors.append(f"end_exact must be {exact} for end_evidence {run.end_evidence!r}, got {run.end_exact!r}")
    if run.tokens_source == TOKENS_TRANSCRIPT and not seen_to_end:
        errors.append(
            f"tokens_source 'transcript' (the whole Run) needs an observed end, not {run.end_evidence!r}"
        )
    return errors


def _validate_run_for_persistence(run: Run) -> None:
    """Fail before SQLite binding if a Run violates the Ledger scalar contract."""
    errors: list[str] = []

    for field in _REQUIRED_TEXT_RUN_FIELDS:
        value = getattr(run, field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be a non-empty str, got {type(value).__name__}")

    for field in _OPTIONAL_TEXT_RUN_FIELDS:
        value = getattr(run, field)
        if value is not None and not isinstance(value, str):
            errors.append(f"{field} must be str|None, got {type(value).__name__}")

    for field in _JSON_TEXT_RUN_FIELDS:
        value = getattr(run, field)
        if value is None:
            continue
        if not isinstance(value, str):
            errors.append(f"{field} must be JSON text or None, got {type(value).__name__}")
            continue
        try:
            json.loads(value)
        except json.JSONDecodeError as exc:
            errors.append(f"{field} must parse as JSON text: {exc.msg}")

    for field in _INTEGER_RUN_FIELDS:
        value = getattr(run, field)
        if not isinstance(value, int) or isinstance(value, bool):
            errors.append(f"{field} must be int, got {type(value).__name__}")

    if run.end_exact is not None and run.end_exact not in (0, 1):
        errors.append(f"end_exact must be 0, 1 or None, got {run.end_exact!r}")

    # A label nobody can read is not a label: a figure has to say what it is.
    if run.tokens_source is not None and run.tokens_source not in _TOKENS_ARE:
        errors.append(f"tokens_source must be one of {sorted(_TOKENS_ARE)} or None, got {run.tokens_source!r}")

    errors.extend(_says_more_than_its_evidence(run))

    if isinstance(run.outcome, str) and run.outcome not in ALLOWED_RUN_OUTCOMES:
        errors.append(
            "outcome must be one of "
            f"{sorted(ALLOWED_RUN_OUTCOMES)}, got {run.outcome!r}"
        )

    if errors:
        raise ValueError("invalid Run for Ledger persistence: " + "; ".join(errors))


def canonical_migration_sql() -> str:
    """The base schema script. Idempotent to apply."""
    here = Path(__file__).resolve().parent.parent
    return (here / "state" / "migrations" / "001_init.sql").read_text()


_FIELD_NAMES: dict[type, frozenset[str]] = {}


def _decode(cls, row: sqlite3.Row):
    """Build a record from a row, reading only the columns this release knows.

    A later release may add columns. A Ledger it has written must stay
    readable here, so an unknown column is skipped and not an error.
    """
    names = _FIELD_NAMES.get(cls)
    if names is None:
        names = _FIELD_NAMES[cls] = frozenset(f.name for f in fields(cls))
    return cls(**{key: row[key] for key in row.keys() if key in names})


_REQUIRED_TABLES = ("roles", "executors", "tasks", "runs", "decisions")
_CREATE_INDEX = re.compile(r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.IGNORECASE)


def schema_gaps(conn: sqlite3.Connection) -> list[str]:
    """What `Ledger.initialize` would still change in this database.

    Reads only. An empty list means the tables are up to date and opening the
    Ledger changes nothing in them.
    """
    gaps: list[str] = []
    master = {
        (row[0], row[1]): (row[2] or "")
        for row in conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
    }
    tables = {name for kind, name in master if kind == "table"}
    indexes = {name for kind, name in master if kind == "index"}
    for table in _REQUIRED_TABLES:
        if table not in tables:
            gaps.append(f"table `{table}` is missing")
    if "runs" in tables:
        ddl = master[("table", "runs")]
        absent = [o for o in sorted(ALLOWED_RUN_OUTCOMES) if f"'{o}'" not in ddl]
        if absent:
            gaps.append("`runs.outcome` does not admit " + ", ".join(f"`{o}`" for o in absent))
    for table, column, _column_type in Ledger._BACKFILL_COLUMNS:
        if table not in tables:
            continue
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            gaps.append(f"column `{table}.{column}` is missing")
    for index in _CREATE_INDEX.findall(canonical_migration_sql()):
        if index not in indexes:
            gaps.append(f"index `{index}` is missing")
    for index, table, _column in Ledger._LATE_INDEXES:
        if table in tables and index not in indexes:
            gaps.append(f"index `{index}` is missing")
    return gaps


# --- Ledger -------------------------------------------------------------


class Ledger:
    """SQLite ledger. One instance per process; reuse across queries.

    PERFORMANCE.md R4 (connection pooling): one connection per process,
    opened once. Hooks that fork into subprocesses each open their own.
    """

    def __init__(self, db_path: Path | str, jsonl_path: Path | str | None = None):
        # `jsonl_path` is accepted and ignored. Releases before 0.4.0 wrote a
        # second copy of every Run to that file; it was never read back, and
        # the copy is no longer written.
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._conn.close()

    def initialize(self, migration_sql: str) -> None:
        """Apply a migration script. Idempotent (CREATE TABLE IF NOT EXISTS).

        Also applies backward-compatible column additions and the
        CHECK-constraint rebuild for Ledgers created before those
        constraints were introduced. SQLite has no `ALTER TABLE ADD COLUMN
        IF NOT EXISTS`, so we read the live schema via `PRAGMA table_info`
        and only run the ALTER when the column is actually missing. The
        CHECK-constraint rebuild uses the standard create-copy-drop-rename
        pattern, gated on a substring check against `sqlite_master` so a
        second initialize() call is a no-op.
        """
        self._conn.executescript(migration_sql)
        # First pass adds the columns the 002 rebuild needs to copy
        # (failure_reason, quality_state, quality_findings_json on
        # pre-002 databases).
        self._add_missing_columns()
        # Now the rebuild can safely copy those columns into the new
        # runs table with the extended CHECK constraint.
        self._apply_outcome_extended_migration()
        # Re-run the backfill so the post-002 schema picks up the 003
        # columns the rebuild dropped on its way through. Idempotent —
        # `PRAGMA table_info` skips any column already present.
        self._add_missing_columns()
        # 004: admit the `unknown` outcome. A CHECK constraint cannot be
        # altered in place, so the table is rebuilt once, copying every column.
        self._apply_unknown_outcome_migration()
        self._create_late_indexes()
        self._reclassify_recording_failed_salvage_rows()

    # Columns introduced after 001_init.sql. Each entry is
    # (table, column_name, column_type). New entries appended over time;
    # the loop handles each idempotently against PRAGMA table_info.
    _BACKFILL_COLUMNS: tuple[tuple[str, str, str], ...] = (
        ("runs", "failure_reason", "TEXT"),
        ("runs", "quality_state", "TEXT"),
        ("runs", "quality_findings_json", "TEXT"),
        # 003_run_provenance: additive provenance + token-economics columns.
        ("runs", "role_version", "TEXT"),
        ("runs", "requested_model_tier", "TEXT"),
        ("runs", "model_source", "TEXT"),
        ("runs", "deliverable_ref_json", "TEXT"),
        ("runs", "files_touched_json", "TEXT"),
        ("runs", "tool_use_json", "TEXT"),
        ("runs", "review_findings_json", "TEXT"),
        ("runs", "cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("runs", "cache_create_tokens", "INTEGER NOT NULL DEFAULT 0"),
        ("runs", "orchestration_tokens", "INTEGER NOT NULL DEFAULT 0"),
        # 004_lifecycle_evidence: reported / runtime / verified kept apart,
        # the evidence that closed the Run, and who wrote the row.
        ("runs", "reported_outcome", "TEXT"),
        ("runs", "runtime_outcome", "TEXT"),
        ("runs", "verified_state", "TEXT"),
        ("runs", "end_evidence", "TEXT"),
        ("runs", "end_exact", "INTEGER"),
        ("runs", "tokens_source", "TEXT"),
        ("runs", "writer_version", "TEXT"),
        ("runs", "runtime_version", "TEXT"),
        ("runs", "agent_id", "TEXT"),
        ("runs", "session_id", "TEXT"),
        ("runs", "tool_use_id", "TEXT"),
    )

    # Indexes on columns that were added after 001_init.sql. They cannot live
    # in that script: on an older Ledger it runs before the columns exist.
    # Each entry is (index_name, table, column).
    _LATE_INDEXES: tuple[tuple[str, str, str], ...] = (
        ("idx_runs_agent", "runs", "agent_id"),
        ("idx_runs_tool_use", "runs", "tool_use_id"),
    )

    def _create_late_indexes(self) -> None:
        for index, table, column in self._LATE_INDEXES:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {index} ON {table}({column})")

    def _add_missing_columns(self) -> None:
        for table, column, column_type in self._BACKFILL_COLUMNS:
            existing = {
                row[1]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in existing:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {column_type}"
                )

    def _apply_outcome_extended_migration(self) -> None:
        """Apply `002_outcome_extended.sql` if the runs table predates it.

        The 002 migration cannot live inside the canonical migration_sql
        because it issues `PRAGMA foreign_keys = OFF` outside any
        transaction, which SQLite refuses inside `executescript`. We
        guard on the table DDL stored in `sqlite_master.sql`: if the
        extended outcome literals are already in the runs table's CREATE
        statement, the migration has already been applied and we skip.
        """
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'"
        ).fetchone()
        if row is None:
            return
        existing_ddl = row[0] or ""
        if (
            "'interrupted'" in existing_ddl
            and "'budget_exceeded'" in existing_ddl
            and "'recording_failed'" in existing_ddl
        ):
            return
        migrations_dir = (
            Path(__file__).resolve().parent.parent / "state" / "migrations"
        )
        script = (migrations_dir / "002_outcome_extended.sql").read_text()
        # `executescript` cannot wrap a PRAGMA-foreign-keys-OFF / BEGIN /
        # COMMIT sequence cleanly, so run statements separately.
        self._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self._conn.executescript(script)
        finally:
            self._conn.execute("PRAGMA foreign_keys = ON")

    def _apply_unknown_outcome_migration(self) -> None:
        """Rebuild `runs` so its CHECK constraint admits `unknown`. Idempotent.

        Guarded on the stored DDL, like the 002 rebuild. Every column present
        in the old table is copied by name, so no data is dropped whatever
        release created the database.
        """
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'"
        ).fetchone()
        if row is None or "'unknown'" in (row[0] or ""):
            return
        info = self._conn.execute("PRAGMA table_info(runs)").fetchall()
        column_defs: list[str] = []
        names: list[str] = []
        for _cid, name, col_type, notnull, default, pk in info:
            names.append(name)
            if name == "run_id":
                column_defs.append("run_id TEXT PRIMARY KEY")
                continue
            if name == "outcome":
                allowed = ", ".join(f"'{o}'" for o in sorted(ALLOWED_RUN_OUTCOMES))
                column_defs.append(f"outcome TEXT NOT NULL CHECK (outcome IN ({allowed}))")
                continue
            piece = f"{name} {col_type or 'TEXT'}"
            if name == "executor_id":
                piece += " NOT NULL REFERENCES executors(executor_id)"
            elif name == "task_id":
                piece += " NOT NULL REFERENCES tasks(task_id)"
            else:
                if notnull:
                    piece += " NOT NULL"
                if default is not None:
                    piece += f" DEFAULT {default}"
            column_defs.append(piece)
        cols = ", ".join(names)
        # Every interpolated name comes from this database's own
        # `PRAGMA table_info(runs)`; no value from outside is placed in the
        # statement. Not an injection surface.
        script = (
            "BEGIN;\n"  # nosec B608
            f"CREATE TABLE runs_v4 ({', '.join(column_defs)});\n"
            f"INSERT INTO runs_v4 ({cols}) SELECT {cols} FROM runs;\n"
            "DROP TABLE runs;\n"
            "ALTER TABLE runs_v4 RENAME TO runs;\n"
            "CREATE INDEX IF NOT EXISTS idx_runs_window   ON runs(window_id);\n"
            "CREATE INDEX IF NOT EXISTS idx_runs_executor ON runs(executor_id);\n"
            "CREATE INDEX IF NOT EXISTS idx_runs_task     ON runs(task_id);\n"
            "CREATE INDEX IF NOT EXISTS idx_runs_ended_ts ON runs(ended_ts);\n"
            "COMMIT;\n"
        )
        self._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self._conn.executescript(script)
        finally:
            self._conn.execute("PRAGMA foreign_keys = ON")

    def _hook_log_path_for_db(self) -> Path:
        """Return the hook log path for the project that owns this DB."""
        return self.db_path.parent.parent / "hooks" / "log.jsonl"

    def _reclassify_recording_failed_salvage_rows(self) -> None:
        """Promote mislabeled interrupted salvage rows to recording_failed."""
        entries = {
            entry.run_id: entry
            for entry in read_post_task_failed_log_entries(self._hook_log_path_for_db())
            if entry.run_id
        }
        if not entries:
            return
        with self.transaction() as conn:
            for run_id, entry in entries.items():
                conn.execute(
                    """
                    UPDATE runs
                    SET outcome = ?, failure_reason = ?
                    WHERE run_id = ? AND outcome = ?
                    """,
                    (
                        OUTCOME_RECORDING_FAILED,
                        recording_failure_reason(entry),
                        run_id,
                        OUTCOME_INTERRUPTED,
                    ),
                )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a transactional connection. Auto-commit on success, rollback on error."""
        try:
            self._conn.execute("BEGIN")
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    # --- Writes ---------------------------------------------------------

    def run_exists(self, run_id: str) -> bool:
        """True when a Run with this run_id is already recorded in SQLite."""
        cur = self._conn.execute(
            "SELECT 1 FROM runs WHERE run_id = ? LIMIT 1", (run_id,)
        )
        return cur.fetchone() is not None

    def run_exists_for_agent(self, agent_id: str) -> bool:
        """O(log N) using idx_runs_agent. True when the Run the runtime ran as
        this agent is already recorded."""
        cur = self._conn.execute(
            "SELECT 1 FROM runs WHERE agent_id = ? LIMIT 1", (agent_id,)
        )
        return cur.fetchone() is not None

    def run_exists_for_tool_use(self, tool_use_id: str) -> bool:
        """O(log N) using idx_runs_tool_use. True when the dispatch call with this
        id already has its Run. This is how a result that is delivered a second
        time is recognized, whatever shape the result has."""
        cur = self._conn.execute(
            "SELECT 1 FROM runs WHERE tool_use_id = ? LIMIT 1", (tool_use_id,)
        )
        return cur.fetchone() is not None

    def append_run(self, run: Run) -> bool:
        """Append a Run, idempotently by run_id.

        Returns True when a new row was inserted, False when a row with this
        run_id already existed (insert skipped via ON CONFLICT). A Run is
        written once: recording the same run_id again changes nothing, so
        lifecycle events that arrive twice or in another order give one row.
        """
        _validate_run_for_persistence(run)
        placeholders = ", ".join("?" for _ in _RUN_COLUMNS)
        with self.transaction() as conn:
            cur = conn.execute(
                # The column names are the `Run` dataclass's own field names
                # and every value is bound. Not an injection surface.
                f"INSERT INTO runs ({', '.join(_RUN_COLUMNS)}) VALUES ({placeholders}) "  # nosec B608
                "ON CONFLICT(run_id) DO NOTHING",
                tuple(getattr(run, name) for name in _RUN_COLUMNS),
            )
            return cur.rowcount == 1

    def append_decision(self, decision: Decision) -> bool:
        """Append a Decision, idempotently by decision_id. Written once, like a Run."""
        _validate_decision_for_persistence(decision)
        placeholders = ", ".join("?" for _ in _DECISION_COLUMNS)
        with self.transaction() as conn:
            cur = conn.execute(
                # The column names are the `Decision` dataclass's own field
                # names and every value is bound. Not an injection surface.
                f"INSERT INTO decisions ({', '.join(_DECISION_COLUMNS)}) VALUES ({placeholders}) "  # nosec B608
                "ON CONFLICT(decision_id) DO NOTHING",
                tuple(getattr(decision, name) for name in _DECISION_COLUMNS),
            )
            return cur.rowcount == 1

    def upsert_executor(self, executor: Executor) -> None:
        """Insert or update an Executor by executor_id."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO executors (
                    executor_id, alias, role_id, parent_executor_id,
                    created_ts, last_seen_ts, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(executor_id) DO UPDATE SET
                    last_seen_ts = excluded.last_seen_ts,
                    status = excluded.status
                """,
                (
                    executor.executor_id, executor.alias, executor.role_id,
                    executor.parent_executor_id, executor.created_ts,
                    executor.last_seen_ts, executor.status,
                ),
            )

    def ensure_role(
        self,
        *,
        role_id: str,
        version: str,
        spec_path: str,
        model_tier: str,
        created_ts: str | None = None,
    ) -> None:
        """O(log N) insert-if-absent using roles primary key."""
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO roles "
                "(role_id, version, spec_path, model_tier, created_ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    role_id,
                    version,
                    spec_path,
                    model_tier,
                    created_ts or datetime.now().isoformat(),
                ),
            )

    def ensure_task(
        self,
        *,
        task_id: str,
        task_type: str,
        status: str,
        manifest_path: str | None = None,
        parent_task_id: str | None = None,
        created_ts: str | None = None,
    ) -> None:
        """O(log N) insert-if-absent using tasks primary key."""
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO tasks "
                "(task_id, task_type, status, manifest_path, parent_task_id, created_ts) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    task_type,
                    status,
                    manifest_path,
                    parent_task_id,
                    created_ts or datetime.now().isoformat(),
                ),
            )

    # --- Named queries (PERFORMANCE.md R1 + R5) -------------------------

    def get_recent_runs(
        self, limit: int = 50, since: datetime | None = None
    ) -> list[Run]:
        """O(log N + K) using idx_runs_ended_ts. K = limit (default 50)."""
        if since is not None:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE ended_ts >= ? "
                "ORDER BY ended_ts DESC LIMIT ?",
                (since.isoformat(), limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY ended_ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_decode(Run, row) for row in rows]

    def get_run(self, run_id: str) -> Run | None:
        """O(log N) using the runs primary key."""
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return _decode(Run, row) if row else None

    def find_run_ids(self, prefix: str, limit: int = 5) -> list[str]:
        """Run ids that start with `prefix`, oldest first. A range scan on the
        runs primary key: O(log N + K), K = limit."""
        rows = self._conn.execute(
            "SELECT run_id FROM runs WHERE run_id >= ? AND run_id < ? ORDER BY run_id LIMIT ?",
            (prefix, prefix + "\uffff", limit),
        ).fetchall()
        return [row["run_id"] for row in rows]

    def get_decisions_for_run(self, run_id: str) -> list[Decision]:
        """O(log N + K) using idx_decisions_run. Oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM decisions WHERE run_id = ? ORDER BY decided_ts, decision_id",
            (run_id,),
        ).fetchall()
        return [_decode(Decision, row) for row in rows]

    def latest_decision(self, run_id: str, gate: str) -> Decision | None:
        """The last Decision recorded for this Run at this gate, or None."""
        row = self._conn.execute(
            "SELECT * FROM decisions WHERE run_id = ? AND gate = ? "
            "ORDER BY decided_ts DESC, decision_id DESC LIMIT 1",
            (run_id, gate),
        ).fetchone()
        return _decode(Decision, row) if row else None

    def get_recent_decisions(
        self, limit: int = 20, since: datetime | None = None
    ) -> list[Decision]:
        """O(log N + K) using idx_decisions_ts. Newest first, K = limit."""
        if since is not None:
            rows = self._conn.execute(
                "SELECT * FROM decisions WHERE decided_ts >= ? "
                "ORDER BY decided_ts DESC, decision_id DESC LIMIT ?",
                (since.isoformat(), limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM decisions ORDER BY decided_ts DESC, decision_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_decode(Decision, row) for row in rows]

    def get_runs_by_executor(self, executor_id: str, limit: int = 50) -> list[Run]:
        """O(log N + K) using idx_runs_executor."""
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE executor_id = ? "
            "ORDER BY ended_ts DESC LIMIT ?",
            (executor_id, limit),
        ).fetchall()
        return [_decode(Run, row) for row in rows]

    def count_runs_by_executor(self, executor_id: str) -> int:
        """O(log N) using idx_runs_executor."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM runs WHERE executor_id = ?",
            (executor_id,),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_runs_by_task(self, task_id: str, limit: int = 50) -> list[Run]:
        """O(log N + K) using idx_runs_task."""
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE task_id = ? "
            "ORDER BY ended_ts DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [_decode(Run, row) for row in rows]

    def get_window_burn(self, window_id: str) -> WindowSummary:
        """O(K) using idx_runs_window. K = runs in window.

        Also counts the Runs whose figure is a floor or an estimate, so that
        whoever shows the totals can say what they are.
        """
        try:
            row = self._conn.execute(
                """
                SELECT COUNT(*)               AS cnt,
                       COALESCE(SUM(tokens_in),  0) AS ti,
                       COALESCE(SUM(tokens_out), 0) AS tos,
                       COALESCE(SUM(tokens_source IN (?, ?)), 0) AS floors,
                       COALESCE(SUM(tokens_source = ?), 0)       AS estimates
                FROM runs WHERE window_id = ?
                """,
                (*TOKEN_FLOOR_SOURCES, TOKENS_ESTIMATE, window_id),
            ).fetchone()
            floors, estimates = int(row["floors"]), int(row["estimates"])
        except sqlite3.OperationalError:
            # A Ledger an earlier version wrote, opened for reading only and so
            # not brought up to date: its Runs carry no label to count.
            row = self._conn.execute(
                """
                SELECT COUNT(*)               AS cnt,
                       COALESCE(SUM(tokens_in),  0) AS ti,
                       COALESCE(SUM(tokens_out), 0) AS tos
                FROM runs WHERE window_id = ?
                """,
                (window_id,),
            ).fetchone()
            floors = estimates = 0
        return WindowSummary(
            window_id=window_id,
            total_runs=row["cnt"],
            total_tokens_in=row["ti"],
            total_tokens_out=row["tos"],
            floor_runs=floors,
            estimated_runs=estimates,
        )

    def get_outcome_counts(self) -> dict[str, int]:
        """O(N) single-pass aggregate over runs; rides no index by design.

        `GROUP BY outcome` has no supporting index (verified: `SCAN runs`
        + temp b-tree), but the result set is bounded by the seven
        ALLOWED_RUN_OUTCOMES literals (R5), so the output never grows
        with Ledger size. Principal-invoked stats surface only — never
        called from hooks, so the R7 latency budget does not apply.
        """
        rows = self._conn.execute(
            "SELECT outcome, COUNT(*) AS cnt FROM runs GROUP BY outcome"
        ).fetchall()
        return {row["outcome"]: int(row["cnt"]) for row in rows}

    def get_ok_verification_counts(self) -> dict[str, int]:
        """O(N) single-pass aggregate over runs, like `get_outcome_counts`.

        For Runs whose outcome is `ok`: how many the quality gate verified,
        and how many are as the agent reported them. The result has at most
        four keys (the verified states), so it never grows with the Ledger.
        A Run from before the verified state was recorded counts as
        `not_run`. Principal-invoked stats surface only.
        """
        rows = self._conn.execute(
            "SELECT COALESCE(verified_state, 'not_run') AS state, COUNT(*) AS cnt "
            "FROM runs WHERE outcome = 'ok' GROUP BY state"
        ).fetchall()
        return {row["state"]: int(row["cnt"]) for row in rows}

    def get_executor_run_counts(self, limit: int = 5) -> list[ExecutorRunCount]:
        """O(N + E log E) using idx_runs_executor; E = distinct Executors.

        The covering index groups runs by executor_id in index order, the
        executors primary key resolves alias/role_id once per group, and
        the temp b-tree sorts E group rows — never N run rows. K = limit
        rows returned (R5, default 5).
        """
        rows = self._conn.execute(
            """
            SELECT e.alias AS alias, e.role_id AS role_id,
                   COUNT(*) AS run_count
            FROM runs r
            INNER JOIN executors e ON e.executor_id = r.executor_id
            GROUP BY r.executor_id
            ORDER BY run_count DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            ExecutorRunCount(
                alias=row["alias"],
                role_id=row["role_id"],
                run_count=int(row["run_count"]),
            )
            for row in rows
        ]

    def get_executor_by_alias(self, alias: str) -> Executor | None:
        """O(log N) using idx_executors_alias."""
        row = self._conn.execute(
            "SELECT * FROM executors WHERE alias = ?",
            (alias,),
        ).fetchone()
        return _decode(Executor, row) if row else None

    def get_executor(self, executor_id: str) -> Executor | None:
        """O(log N) using executors primary key."""
        row = self._conn.execute(
            "SELECT * FROM executors WHERE executor_id = ?",
            (executor_id,),
        ).fetchone()
        return _decode(Executor, row) if row else None

    def get_active_executors(
        self, since: datetime, limit: int = 50
    ) -> list[Executor]:
        """O(log N + K) using idx_executors_last_seen."""
        rows = self._conn.execute(
            "SELECT * FROM executors WHERE last_seen_ts >= ? "
            "ORDER BY last_seen_ts DESC LIMIT ?",
            (since.isoformat(), limit),
        ).fetchall()
        return [_decode(Executor, row) for row in rows]

    def get_role(self, role_id: str) -> Role | None:
        """O(log N) using roles primary key."""
        row = self._conn.execute(
            "SELECT * FROM roles WHERE role_id = ?",
            (role_id,),
        ).fetchone()
        return _decode(Role, row) if row else None

    def get_active_executor_for_role(self, role_id: str) -> Executor | None:
        """O(log N + K) using idx_executors_role; K = active executors for role."""
        row = self._conn.execute(
            "SELECT * FROM executors WHERE role_id = ? AND status = 'active' "
            "ORDER BY last_seen_ts DESC LIMIT 1",
            (role_id,),
        ).fetchone()
        return _decode(Executor, row) if row else None

    def get_related_executors(
        self, executor: Executor, limit: int = 50
    ) -> list[Executor]:
        """O(log N + K) using executor primary key and parent_executor_id scan.

        v0.1.0 does not index `parent_executor_id` because fan-out groups are
        small. The limit bounds the scan result used by relaunch context.
        """
        if not executor.parent_executor_id:
            return []
        related: list[Executor] = []
        seen: set[str] = {executor.executor_id}

        rows = self._conn.execute(
            "SELECT * FROM executors WHERE parent_executor_id = ? "
            "AND executor_id != ? "
            "ORDER BY created_ts DESC LIMIT ?",
            (executor.parent_executor_id, executor.executor_id, limit),
        ).fetchall()
        for row in rows:
            if row["executor_id"] in seen:
                continue
            related.append(_decode(Executor, row))
            seen.add(row["executor_id"])

        parent = self.get_executor(executor.parent_executor_id)
        if parent is not None and parent.executor_id not in seen:
            related.append(parent)
        return related

    def count_pattern_runs(self, role_id: str, task_type: str) -> int:
        """How many Runs of this Role on this task type ended `ok`.

        The cost gate reads this to tell whether a Manifest pattern is still
        new. A Run that failed, or whose end was not seen, does not make a
        pattern familiar. O(K) bounded by runs for role/task pattern via
        indexed joins.
        """
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM runs r
            INNER JOIN tasks t ON t.task_id = r.task_id
            INNER JOIN executors e ON e.executor_id = r.executor_id
            WHERE e.role_id = ? AND t.task_type = ? AND r.outcome = 'ok'
            """,
            (role_id, task_type),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def update_task_status(self, task_id: str, status: str) -> None:
        """O(log N) using tasks primary key."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET status = ? WHERE task_id = ?",
                (status, task_id),
            )

    # --- Export --------------------------------------------------------

    def export_runs(self, out: IO[str]) -> int:
        """Write every Run as one JSON object per line, oldest first.

        An on-request copy for reading and analysis. It is not a backup: it
        holds Runs only. Returns the number of lines written.
        """
        count = 0
        for row in self._conn.execute("SELECT * FROM runs ORDER BY started_ts, run_id"):
            out.write(json.dumps(dict(row)) + "\n")
            count += 1
        return count
