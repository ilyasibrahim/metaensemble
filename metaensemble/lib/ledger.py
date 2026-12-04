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
RUNTIME_COMPLETED = "completed"            # a result was delivered
RUNTIME_FAILED = "failed"                  # the runtime reported an error
RUNTIME_ENDED_UNOBSERVED = "ended_unobserved"  # no longer running; nothing says how it ended
RUNTIME_UNKNOWN = "unknown"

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
    end_exact: int | None = None           # 1: ended_ts is the observed end; 0: "ended by", an upper bound
    # transcript | transcript_plus_last_request | result_last_request | estimate
    tokens_source: str | None = None
    writer_version: str | None = None      # framework version that wrote the row
    runtime_version: str | None = None     # runtime version that produced the Run
    agent_id: str | None = None            # the runtime's id for the subagent
    session_id: str | None = None          # the session that dispatched it
    tool_use_id: str | None = None         # the runtime's id for the dispatch call itself


_RUN_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(Run))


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


_REQUIRED_TABLES = ("roles", "executors", "tasks", "runs")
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
        """O(K) using idx_runs_window. K = runs in window."""
        row = self._conn.execute(
            """
            SELECT COUNT(*)               AS cnt,
                   COALESCE(SUM(tokens_in),  0) AS ti,
                   COALESCE(SUM(tokens_out), 0) AS tos
            FROM runs WHERE window_id = ?
            """,
            (window_id,),
        ).fetchone()
        return WindowSummary(
            window_id=window_id,
            total_runs=row["cnt"],
            total_tokens_in=row["ti"],
            total_tokens_out=row["tos"],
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
        """O(K) bounded by runs for role/task pattern via indexed joins."""
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM runs r
            INNER JOIN tasks t ON t.task_id = r.task_id
            INNER JOIN executors e ON e.executor_id = r.executor_id
            WHERE e.role_id = ? AND t.task_type = ?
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
