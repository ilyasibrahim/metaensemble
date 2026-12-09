"""Snapshots of a project's Ledger, restoring them, and moving a project that
adopted an earlier release to this one.

The Ledger is a SQLite database in write-ahead-log mode. A committed Run can
sit in the `-wal` file and not yet in the main file, so a copy of the main
file alone silently loses rows. Every snapshot here is taken through SQLite's
own backup interface, compared with the Ledger table by table, and restored
into a scratch folder to prove that it can be, before it is reported as taken.

Nothing in this module deletes a Ledger, a Run or a state folder. A restore
first snapshots what it is about to replace.

These are operator commands. They read a database as a database, whatever
release shaped its tables, which is why they hold their own SQL and do not go
through the Ledger's named queries. No hook, skill or slash command calls
them.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from metaensemble.lib.project import (
    LEGACY_ADOPTION_FILENAME,
    adoption_path,
    has_legacy_adoption,
    has_unrecognized_adoption,
    is_adopted,
    read_adoption,
    refuses_adoption,
    remove_adoption,
    unrecognized_adoption_reason,
    write_adoption,
)

SNAPSHOT_SCHEMA = 1
SNAPSHOTS_DIRNAME = "snapshots"
SNAPSHOT_MANIFEST = "snapshot.json"
LEDGER_FILENAME = "department.db"
JOURNAL_FILENAME = "migration.json"
INVENTORY_FILENAME = "legacy-runs.json"
PARTIAL_SUFFIX = ".partial"

# How long a snapshot or a restore waits for another process to release the
# Ledger, and how often a snapshot is retried when the Ledger changes under it.
BUSY_SECONDS = 30.0
SNAPSHOT_ATTEMPTS = 3

# Folders a search for stray state never needs to enter.
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "site-packages", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
})
_WALK_LIMIT = 50_000


class SnapshotError(RuntimeError):
    """A snapshot could not be taken, checked or restored."""


class LedgerBusy(SnapshotError):
    """The Ledger is being written to, or is held, by another process."""


class MigrationError(RuntimeError):
    """A migration could not be completed. The project was left as it was, or
    put back as it was."""


# --- Small helpers ---------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _slug(text: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "-" for ch in text.strip().lower())
    return "-".join(part for part in cleaned.split("-") if part) or "snapshot"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_json(path: Path, data: Any) -> None:
    """Write JSON so that a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w") as handle:
        handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    tmp.replace(path)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _framework_version() -> str:
    from metaensemble import __version__

    return str(__version__)


def _connect_readonly(path: Path, *, leave_no_trace: bool = False) -> sqlite3.Connection:
    """Open a database for reading only. The database file is never changed.

    Reading a database that uses a write-ahead log can still leave SQLite's
    `-shm` and `-wal` side files beside it. `leave_no_trace` avoids that for
    folders that must not be touched at all: when there is no log to read, the
    file is opened as immutable and nothing is created.
    """
    path = Path(path)
    if not path.is_file():
        raise SnapshotError(f"there is no database at {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    if leave_no_trace:
        log = Path(str(path) + "-wal")
        try:
            log_is_empty = not log.exists() or log.stat().st_size == 0
        except OSError:
            log_is_empty = False
        if log_is_empty:
            uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_SECONDS)


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(path), isolation_level=None, timeout=BUSY_SECONDS)


# SQLite's result codes for "another connection holds the lock".
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6


def _backup(source: sqlite3.Connection, target: sqlite3.Connection, *, what: str) -> None:
    """Copy `source` into `target` through SQLite's backup interface, and give up
    after `BUSY_SECONDS` if another process holds the lock.

    The standard library's `backup` retries a locked database for ever. Left
    alone, a restore would hang for as long as some other process kept a
    write open. An abandoned copy leaves the target as it was: SQLite rolls
    back what an unfinished backup wrote.
    """
    deadline = time.monotonic() + BUSY_SECONDS

    def progress(status: int, _remaining: int, _total: int) -> None:
        if status in (_SQLITE_BUSY, _SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise LedgerBusy(f"{what} is in use by another process")

    try:
        source.backup(target, progress=progress, sleep=0.05)
    except sqlite3.Error as exc:
        if _is_busy(exc):
            raise LedgerBusy(f"{what} is in use by another process") from exc
        raise


# --- What is in a Ledger ---------------------------------------------------


@dataclass(frozen=True)
class TableDigest:
    rows: int
    sha256: str
    columns: tuple[str, ...]


@dataclass(frozen=True)
class LedgerDigest:
    """Row counts and a fingerprint of every row of every table.

    Two Ledgers with the same digest hold the same rows, whatever order the
    rows are stored in.
    """

    tables: dict[str, TableDigest]
    schema_sha256: str

    @property
    def runs(self) -> int:
        table = self.tables.get("runs")
        return table.rows if table is not None else 0

    def columns(self) -> dict[str, tuple[str, ...]]:
        return {name: table.columns for name, table in self.tables.items()}

    def differences(self, other: "LedgerDigest", *, compare_schema: bool = True) -> list[str]:
        """What differs between this Ledger and another, in plain words."""
        out: list[str] = []
        if compare_schema and self.schema_sha256 != other.schema_sha256:
            out.append("the table definitions differ")
        for name in sorted(set(self.tables) | set(other.tables)):
            mine, theirs = self.tables.get(name), other.tables.get(name)
            if mine is None or theirs is None:
                out.append(f"table `{name}` is missing on one side")
            elif mine.rows < 0 or theirs.rows < 0:
                out.append(f"table `{name}` has lost a column")
            elif mine.rows != theirs.rows:
                out.append(f"table `{name}` has {mine.rows} row(s) against {theirs.rows}")
            elif mine.sha256 != theirs.sha256:
                out.append(f"table `{name}` has the same number of rows with different contents")
        return out

    def to_json(self) -> dict:
        return {
            "schema_sha256": self.schema_sha256,
            "tables": {
                name: {"rows": t.rows, "sha256": t.sha256, "columns": list(t.columns)}
                for name, t in sorted(self.tables.items())
            },
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "LedgerDigest":
        tables = {
            str(name): TableDigest(
                rows=int(entry["rows"]),
                sha256=str(entry["sha256"]),
                columns=tuple(str(c) for c in entry.get("columns", ())),
            )
            for name, entry in dict(data.get("tables") or {}).items()
        }
        return cls(tables=tables, schema_sha256=str(data.get("schema_sha256") or ""))


def _encode_row(row: Sequence[Any]) -> bytes:
    """One row as bytes, with each value's type kept apart from its text."""
    parts: list[str] = []
    for value in row:
        if value is None:
            parts.append("n")
        elif isinstance(value, bytes):
            parts.append("b" + value.hex())
        elif isinstance(value, bool):
            parts.append("i" + str(int(value)))
        elif isinstance(value, int):
            parts.append("i" + str(value))
        elif isinstance(value, float):
            parts.append("f" + repr(value))
        else:
            parts.append("s" + str(value))
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [row[0] for row in rows]


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({_quote(table)})").fetchall()]


def _table_digest(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> TableDigest:
    ordered = sorted(columns)
    select = ", ".join(_quote(column) for column in ordered)
    hashes = sorted(
        hashlib.sha256(_encode_row(tuple(row))).digest()
        for row in conn.execute(f"SELECT {select} FROM {_quote(table)}")  # nosec B608 - names come from the schema
    )
    digest = hashlib.sha256()
    digest.update(json.dumps(ordered).encode("utf-8"))
    for item in hashes:
        digest.update(item)
    return TableDigest(rows=len(hashes), sha256=digest.hexdigest(), columns=tuple(ordered))


def ledger_digest(
    conn: sqlite3.Connection,
    *,
    columns: Mapping[str, Sequence[str]] | None = None,
) -> LedgerDigest:
    """Fingerprint a Ledger inside one read transaction.

    With `columns`, only those tables and columns are read. That is how a
    Ledger whose tables have since gained columns is compared with what it
    held before: every value it had must still be there.
    """
    opened_here = not conn.in_transaction
    if opened_here:
        conn.execute("BEGIN")
    try:
        tables: dict[str, TableDigest] = {}
        if columns is None:
            for table in _user_tables(conn):
                tables[table] = _table_digest(conn, table, _table_columns(conn, table))
            schema_rows = conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
            schema = hashlib.sha256(
                json.dumps([list(row) for row in schema_rows]).encode("utf-8")
            ).hexdigest()
        else:
            present = set(_user_tables(conn))
            for table, wanted in columns.items():
                if table not in present:
                    continue
                have = set(_table_columns(conn, table))
                if not set(wanted) <= have:
                    tables[table] = TableDigest(rows=-1, sha256="", columns=tuple(sorted(wanted)))
                    continue
                tables[table] = _table_digest(conn, table, wanted)
            schema = ""
        return LedgerDigest(tables=tables, schema_sha256=schema)
    finally:
        if opened_here:
            conn.execute("ROLLBACK")


def read_digest(db_path: Path, *, columns: Mapping[str, Sequence[str]] | None = None) -> LedgerDigest:
    with closing(_connect_readonly(db_path)) as conn:
        return ledger_digest(conn, columns=columns)


@dataclass(frozen=True)
class LedgerFacts:
    """What a Ledger holds, read without changing it."""

    path: Path
    exists: bool
    error: str | None = None
    runs: int = 0
    legacy_runs: int = 0
    by_outcome: dict[str, int] = field(default_factory=dict)
    first_started: str | None = None
    last_started: str | None = None
    schema_gaps: tuple[str, ...] = ()

    @property
    def readable(self) -> bool:
        return self.exists and self.error is None

    @property
    def schema_current(self) -> bool:
        return self.readable and not self.schema_gaps


def read_ledger_facts(db_path: Path, *, leave_no_trace: bool = False) -> LedgerFacts:
    from metaensemble.lib.ledger import schema_gaps

    db_path = Path(db_path)
    if not db_path.is_file():
        return LedgerFacts(path=db_path, exists=False)
    try:
        with closing(_connect_readonly(db_path, leave_no_trace=leave_no_trace)) as conn:
            gaps = tuple(schema_gaps(conn))
            if "runs" not in _user_tables(conn):
                return LedgerFacts(path=db_path, exists=True, schema_gaps=gaps)
            columns = set(_table_columns(conn, "runs"))
            runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
            if "writer_version" in columns:
                legacy = int(conn.execute(
                    "SELECT COUNT(*) FROM runs WHERE writer_version IS NULL"
                ).fetchone()[0])
            else:
                legacy = runs
            by_outcome = {
                str(row[0]): int(row[1])
                for row in conn.execute("SELECT outcome, COUNT(*) FROM runs GROUP BY outcome ORDER BY outcome")
            }
            first, last = conn.execute("SELECT MIN(started_ts), MAX(started_ts) FROM runs").fetchone()
    except (sqlite3.Error, SnapshotError) as exc:
        return LedgerFacts(path=db_path, exists=True, error=str(exc))
    return LedgerFacts(
        path=db_path, exists=True, runs=runs, legacy_runs=legacy, by_outcome=by_outcome,
        first_started=first, last_started=last, schema_gaps=gaps,
    )


# --- Snapshots -------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """A checked copy of a Ledger and of the Runs that were still pending."""

    path: Path
    created_at: str
    reason: str
    framework_version: str
    digest: LedgerDigest
    ledger_bytes: int
    ledger_sha256: str
    pending: dict[str, str]
    adoption: dict | None
    restore_proved: bool

    @property
    def db_path(self) -> Path:
        return self.path / LEDGER_FILENAME

    @property
    def runs(self) -> int:
        return self.digest.runs


def snapshots_root(state_dir: Path) -> Path:
    """Where a project's snapshots are kept: beside its state, inside the project."""
    return Path(state_dir).parent / SNAPSHOTS_DIRNAME


def _unused(path: Path) -> Path:
    if not path.exists() and not path.with_name(path.name + PARTIAL_SUFFIX).exists():
        return path
    index = 2
    while True:
        candidate = path.with_name(f"{path.name}-{index}")
        if not candidate.exists() and not candidate.with_name(candidate.name + PARTIAL_SUFFIX).exists():
            return candidate
        index += 1


def discard_partial_snapshots(root: Path) -> list[Path]:
    """Remove snapshot folders an interrupted run left half-written.

    A snapshot gets its final name only after it has been checked, so a folder
    still carrying the partial suffix was never reported as a snapshot.
    """
    removed: list[Path] = []
    root = Path(root)
    if not root.is_dir():
        return removed
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and entry.name.endswith(PARTIAL_SUFFIX):
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry)
    return removed


def _copy_ledger_checked(source: Path, dest: Path) -> LedgerDigest:
    """Copy `source` to `dest` through the backup interface and compare them.

    The Ledger is fingerprinted before and after the copy. When the two agree,
    nothing was written in between and the copy must hold exactly that. When
    they do not, the copy is taken again.
    """
    problem = ""
    for _attempt in range(SNAPSHOT_ATTEMPTS):
        if dest.exists():
            dest.unlink()
        with closing(_connect_readonly(source)) as src:
            before = ledger_digest(src)
            with closing(_connect(dest)) as out:
                _backup(src, out, what=f"the Ledger at {source}")
            after = ledger_digest(src)
        # The copy carries the source's write-ahead-log setting. Turn it off so
        # the snapshot is one self-contained file. This needs a connection
        # opened after the copy: the one that received it still believes the
        # file is what it was when it was empty.
        with closing(_connect(dest)) as out:
            mode = out.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if str(mode).lower() != "delete":
            raise SnapshotError(f"the snapshot could not be made a single file (journal mode `{mode}`)")
        with closing(_connect_readonly(dest)) as taken_conn:
            check = taken_conn.execute("PRAGMA integrity_check").fetchone()[0]
            taken = ledger_digest(taken_conn)
        if check != "ok":
            raise SnapshotError(f"the snapshot failed SQLite's integrity check: {check}")
        if before.differences(after):
            problem = "the Ledger was written to while the snapshot was being taken"
            continue
        mismatch = before.differences(taken)
        if mismatch:
            raise SnapshotError("the snapshot does not match the Ledger: " + "; ".join(mismatch))
        return taken
    raise LedgerBusy(
        f"{problem}, {SNAPSHOT_ATTEMPTS} times in a row. Wait for the dispatches running in this "
        "project to finish and try again."
    )


def _is_busy(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _target_is_damaged(target_db: Path) -> bool:
    """True when a file is there and SQLite cannot read it as a database."""
    if not target_db.exists():
        return False
    try:
        with closing(_connect(target_db)) as conn:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as exc:
        if _is_busy(exc):
            raise LedgerBusy(f"the Ledger at {target_db} is in use by another process") from exc
        return True
    return False


def _restore_ledger(snapshot_db: Path, target_db: Path) -> None:
    """Put a snapshot's contents into `target_db`, through the backup interface.

    Writing through SQLite, and not by replacing the file, keeps the target's
    write-ahead log consistent with it and waits for any other process that
    has the Ledger open. Only a target SQLite cannot read at all is replaced
    as a file, and its log is removed first so that it is not replayed onto
    the restored one.
    """
    target_db = Path(target_db)
    target_db.parent.mkdir(parents=True, exist_ok=True)
    damaged = _target_is_damaged(target_db)
    with closing(_connect_readonly(snapshot_db)) as src:
        if not damaged:
            try:
                with closing(_connect(target_db)) as dst:
                    _backup(src, dst, what=f"the Ledger at {target_db}")
            except sqlite3.Error as exc:
                raise SnapshotError(f"the snapshot could not be written to {target_db}: {exc}") from exc
            return
        fresh = target_db.with_name(target_db.name + ".restoring")
        if fresh.exists():
            fresh.unlink()
        with closing(_connect(fresh)) as dst:
            _backup(src, dst, what=f"the Ledger at {target_db}")
    for suffix in ("-wal", "-shm"):
        try:
            Path(str(target_db) + suffix).unlink()
        except FileNotFoundError:
            pass
    fresh.replace(target_db)


def _prove_restore(snapshot_dir: Path, expected: LedgerDigest) -> None:
    """Restore the snapshot into a scratch folder and compare, then discard it."""
    scratch = snapshot_dir / "restore-check"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir()
    try:
        restored = scratch / LEDGER_FILENAME
        _restore_ledger(snapshot_dir / LEDGER_FILENAME, restored)
        with closing(_connect_readonly(restored)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchone()[0]
            got = ledger_digest(conn)
        if check != "ok":
            raise SnapshotError(f"the restored copy failed SQLite's integrity check: {check}")
        mismatch = expected.differences(got)
        if mismatch:
            raise SnapshotError("the snapshot did not restore to what it holds: " + "; ".join(mismatch))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _copy_pending(state_dir: Path, snapshot_dir: Path) -> dict[str, str]:
    """Copy the pending-Run records. Returns their relative names and hashes."""
    source = Path(state_dir) / "pending"
    copied: dict[str, str] = {}
    if not source.is_dir():
        return copied
    for path in sorted(source.rglob("*")):
        if not path.is_file() or path.name.endswith(".tmp"):
            continue
        relative = path.relative_to(source)
        target = snapshot_dir / "pending" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(path, target)
        except FileNotFoundError:
            continue  # the Run was written to the Ledger meanwhile
        copied[relative.as_posix()] = _file_sha256(target)
    return copied


def take_snapshot(
    state_dir: Path,
    *,
    reason: str = "manual",
    dest_root: Path | None = None,
    now: datetime | None = None,
) -> Snapshot:
    """Take a checked snapshot of the Ledger under `state_dir`.

    The snapshot is written to a folder that only gets its final name once the
    copy has been compared with the Ledger and restored in a scratch folder.
    Raises `SnapshotError` and leaves nothing behind when any of that fails.
    """
    state_dir = Path(state_dir)
    source = state_dir / LEDGER_FILENAME
    if not source.is_file():
        raise SnapshotError(f"there is no Ledger at {source}")
    root = Path(dest_root) if dest_root is not None else snapshots_root(state_dir)
    created = now or _now()
    final = _unused(root / f"{_stamp(created)}-{_slug(reason)}")
    partial = final.with_name(final.name + PARTIAL_SUFFIX)
    partial.mkdir(parents=True)
    try:
        digest = _copy_ledger_checked(source, partial / LEDGER_FILENAME)
        pending = _copy_pending(state_dir, partial)
        _prove_restore(partial, digest)
        project_root = state_dir.parent.parent
        record = _read_json(adoption_path(project_root))
        _write_json(partial / SNAPSHOT_MANIFEST, {
            "schema": SNAPSHOT_SCHEMA,
            "created_at": created.isoformat(),
            "reason": reason,
            "framework_version": _framework_version(),
            "sqlite_version": sqlite3.sqlite_version,
            "source": {"ledger": str(source), "state_dir": str(state_dir)},
            "ledger": {
                "file": LEDGER_FILENAME,
                "bytes": (partial / LEDGER_FILENAME).stat().st_size,
                "sha256": _file_sha256(partial / LEDGER_FILENAME),
                "integrity_check": "ok",
                **digest.to_json(),
            },
            "pending": pending,
            "adoption": record,
            "restore_proved": True,
        })
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return load_snapshot(final)


def load_snapshot(path: Path) -> Snapshot:
    """Read a snapshot's manifest. Does not check the snapshot's contents."""
    path = Path(path)
    manifest = _read_json(path / SNAPSHOT_MANIFEST)
    if manifest is None:
        raise SnapshotError(f"{path} is not a snapshot: it has no readable {SNAPSHOT_MANIFEST}")
    if manifest.get("raw"):
        raise SnapshotError(
            f"{path} is a plain copy of a Ledger that could not be read, kept for inspection. "
            "It cannot be restored with this command."
        )
    if manifest.get("schema") != SNAPSHOT_SCHEMA:
        raise SnapshotError(f"{path} was written in a snapshot format this version does not read")
    ledger = manifest.get("ledger")
    if not isinstance(ledger, dict):
        raise SnapshotError(f"{path} has a damaged {SNAPSHOT_MANIFEST}")
    return Snapshot(
        path=path,
        created_at=str(manifest.get("created_at") or ""),
        reason=str(manifest.get("reason") or ""),
        framework_version=str(manifest.get("framework_version") or ""),
        digest=LedgerDigest.from_json(ledger),
        ledger_bytes=int(ledger.get("bytes") or 0),
        ledger_sha256=str(ledger.get("sha256") or ""),
        pending={str(k): str(v) for k, v in dict(manifest.get("pending") or {}).items()},
        adoption=manifest.get("adoption") if isinstance(manifest.get("adoption"), dict) else None,
        restore_proved=bool(manifest.get("restore_proved")),
    )


def verify_snapshot(path: Path) -> Snapshot:
    """Check that a snapshot still holds what its manifest says it holds."""
    snapshot = load_snapshot(path)
    if not snapshot.db_path.is_file():
        raise SnapshotError(f"{snapshot.path} has lost its {LEDGER_FILENAME}")
    if _file_sha256(snapshot.db_path) != snapshot.ledger_sha256:
        raise SnapshotError(f"{snapshot.db_path} has changed since the snapshot was taken")
    try:
        with closing(_connect_readonly(snapshot.db_path)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchone()[0]
            held = ledger_digest(conn)
    except sqlite3.Error as exc:
        raise SnapshotError(f"{snapshot.db_path} cannot be read: {exc}") from exc
    if check != "ok":
        raise SnapshotError(f"{snapshot.db_path} failed SQLite's integrity check: {check}")
    mismatch = snapshot.digest.differences(held)
    if mismatch:
        raise SnapshotError(f"{snapshot.path} does not hold what its manifest lists: " + "; ".join(mismatch))
    return snapshot


def list_snapshots(state_dir: Path) -> list[Snapshot]:
    """The project's snapshots, oldest first. Unreadable folders are skipped."""
    root = snapshots_root(state_dir)
    found: list[Snapshot] = []
    if not root.is_dir():
        return found
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.endswith(PARTIAL_SUFFIX):
            continue
        try:
            found.append(load_snapshot(entry))
        except SnapshotError:
            continue
    found.sort(key=lambda snapshot: (snapshot.created_at, snapshot.path.name))
    return found


def _raw_copy(state_dir: Path, *, reason: str, why: str, now: datetime | None = None) -> Path:
    """Keep a Ledger that SQLite cannot read, file by file, before it is replaced."""
    state_dir = Path(state_dir)
    created = now or _now()
    final = _unused(snapshots_root(state_dir) / f"{_stamp(created)}-{_slug(reason)}-raw")
    final.mkdir(parents=True)
    kept: list[str] = []
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(state_dir / LEDGER_FILENAME) + suffix)
        if source.is_file():
            shutil.copy2(source, final / source.name)
            kept.append(source.name)
    _copy_pending(state_dir, final)
    _write_json(final / SNAPSHOT_MANIFEST, {
        "schema": SNAPSHOT_SCHEMA,
        "raw": True,
        "created_at": created.isoformat(),
        "reason": reason,
        "why": why,
        "files": kept,
    })
    return final


def _run_ids(db_path: Path) -> set[str] | None:
    try:
        with closing(_connect_readonly(db_path)) as conn:
            return {str(row[0]) for row in conn.execute("SELECT run_id FROM runs")}
    except (sqlite3.Error, SnapshotError):
        return None


@dataclass(frozen=True)
class RestoreResult:
    snapshot: Snapshot
    kept_before: Path | None        # what was there, snapshotted before it was replaced
    kept_before_is_raw: bool
    runs_restored: int
    runs_set_aside: tuple[str, ...]  # recorded after the snapshot; absent from the restored Ledger
    pending_restored: tuple[str, ...]


def restore_snapshot(state_dir: Path, snapshot_path: Path) -> RestoreResult:
    """Put a snapshot back as the project's Ledger.

    What is there now is snapshotted first, so a restore can itself be undone.
    Pending-Run records in the snapshot are put back unless their Run is in
    the restored Ledger or a record for it already exists. Nothing pending is
    removed: a dispatch in flight keeps its record.
    """
    state_dir = Path(state_dir)
    snapshot = verify_snapshot(snapshot_path)
    target = state_dir / LEDGER_FILENAME

    kept: Path | None = None
    kept_raw = False
    before_ids: set[str] | None = None
    if target.is_file():
        before_ids = _run_ids(target)
        try:
            kept = take_snapshot(state_dir, reason="before-restore").path
        except LedgerBusy:
            raise
        except (SnapshotError, sqlite3.Error) as exc:
            kept = _raw_copy(state_dir, reason="before-restore", why=str(exc))
            kept_raw = True

    _restore_ledger(snapshot.db_path, target)
    with closing(_connect_readonly(target)) as conn:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
        got = ledger_digest(conn)
        restored_ids = {str(row[0]) for row in conn.execute("SELECT run_id FROM runs")} \
            if "runs" in got.tables else set()
    mismatch = snapshot.digest.differences(got)
    if check != "ok" or mismatch:
        detail = "; ".join(mismatch) or f"integrity check: {check}"
        where = f" What was there before is kept at {kept}." if kept else ""
        raise SnapshotError(f"the restored Ledger does not match the snapshot: {detail}.{where}")

    pending_restored: list[str] = []
    source_pending = snapshot.path / "pending"
    for relative in sorted(snapshot.pending):
        source = source_pending / relative
        destination = state_dir / "pending" / relative
        if not source.is_file() or destination.exists():
            continue
        if "/" not in relative and Path(relative).stem in restored_ids:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        pending_restored.append(relative)

    set_aside = tuple(sorted((before_ids or set()) - restored_ids))
    return RestoreResult(
        snapshot=snapshot,
        kept_before=kept,
        kept_before_is_raw=kept_raw,
        runs_restored=len(restored_ids),
        runs_set_aside=set_aside,
        pending_restored=tuple(pending_restored),
    )


# --- What a migration finds -------------------------------------------------


@dataclass(frozen=True)
class StrayState:
    """A state folder in a place that never adopted the framework."""

    path: Path          # the folder that holds `.metaensemble/state`
    where: str          # how it relates to the project being looked at
    has_ledger: bool
    runs: int | None    # None when there is no Ledger or it cannot be read
    files: int
    unrecognized: bool = False  # carries an adoption record that does not count in that folder

    @property
    def empty(self) -> bool:
        return not self.runs


def _count_files(folder: Path) -> int:
    try:
        return sum(1 for entry in folder.rglob("*") if entry.is_file())
    except OSError:
        return 0


def _stray_at(folder: Path, where: str) -> StrayState:
    state = folder / ".metaensemble" / "state"
    facts = read_ledger_facts(state / LEDGER_FILENAME, leave_no_trace=True)
    return StrayState(
        path=folder,
        where=where,
        has_ledger=facts.exists,
        runs=facts.runs if facts.readable else None,
        files=_count_files(state),
        unrecognized=has_unrecognized_adoption(folder),
    )


def _is_user_level_dir(folder: Path, home: Path) -> bool:
    try:
        return folder.resolve(strict=False) == home.resolve(strict=False)
    except (OSError, RuntimeError):
        return False


def _holds_stray_state(folder: Path, home: Path) -> bool:
    """True when `folder` has a state folder and no claim to be a project."""
    state = folder / ".metaensemble" / "state"
    if not state.is_dir() or is_adopted(folder) or has_legacy_adoption(folder):
        return False
    if _is_user_level_dir(folder, home):
        # `~/.metaensemble/state` is the user-level folder and belongs there.
        # A project Ledger inside it does not.
        return (state / LEDGER_FILENAME).is_file()
    return True


@dataclass(frozen=True)
class NearbyState:
    strays: tuple[StrayState, ...]
    legacy_projects: tuple[Path, ...]   # other folders adopted by an earlier release
    complete: bool                      # False when the search stopped at its limit


def find_nearby_state(project_root: Path, *, home: Path | None = None,
                      look_inside: bool = True) -> NearbyState:
    """State folders around a project that are not the project's own.

    Looks inside the project, at every folder above it, and at the folders the
    runtime has run sessions in. Reads only. With `look_inside` off the folder
    is only a place to look up from, and the folder itself is included.
    """
    project_root = Path(project_root).resolve(strict=False)
    home = (home or Path.home()).resolve(strict=False)
    strays: dict[Path, StrayState] = {}
    legacy: list[Path] = []

    # Inside the project.
    visited = 0
    complete = True
    for current, dirnames, _filenames in (os.walk(project_root) if look_inside else ()):
        visited += 1
        if visited > _WALK_LIMIT:
            complete = False
            break
        here = Path(current)
        dirnames[:] = [
            name for name in dirnames
            if name not in _SKIP_DIRS and name != ".metaensemble"
        ]
        if here == project_root:
            continue
        if (here / ".metaensemble" / "state").is_dir():
            if has_legacy_adoption(here):
                legacy.append(here)
            elif _holds_stray_state(here, home):
                strays[here] = _stray_at(here, "inside this project")

    # Above the project.
    for parent in ((project_root, *project_root.parents) if not look_inside else project_root.parents):
        if parent == Path(parent.anchor):
            continue
        if not look_inside and has_legacy_adoption(parent):
            legacy.append(parent)
            continue
        if _holds_stray_state(parent, home):
            where = "the home directory" if _is_user_level_dir(parent, home) else "above this project"
            strays.setdefault(parent, _stray_at(parent, where))

    # Wherever else the runtime has run a session.
    for folder in _session_folders(home):
        if (look_inside and folder == project_root) or folder in strays:
            continue
        try:
            if has_legacy_adoption(folder):
                if folder not in legacy:
                    legacy.append(folder)
            elif _holds_stray_state(folder, home):
                where = "the home directory" if _is_user_level_dir(folder, home) else "elsewhere on this machine"
                strays[folder] = _stray_at(folder, where)
        except OSError:
            continue

    ordered = tuple(sorted(strays.values(), key=lambda stray: str(stray.path)))
    return NearbyState(strays=ordered, legacy_projects=tuple(sorted(set(legacy))), complete=complete)


def _session_folders(home: Path) -> list[Path]:
    """Folders the runtime has run sessions in, plus the home directory."""
    folders: list[Path] = [home]
    try:
        from metaensemble.lib.installer import _cwd_from_runtime_project_dir
    except Exception:  # nosec B110 - a best-effort listing
        return folders
    registry = home / ".claude" / "projects"
    if not registry.is_dir():
        return folders
    try:
        entries = sorted(registry.iterdir())
    except OSError:
        return folders
    for entry in entries:
        if not entry.is_dir():
            continue
        try:
            path = _cwd_from_runtime_project_dir(entry)
        except Exception:  # nosec B112 - one unreadable entry does not stop the listing
            continue
        if path is not None:
            resolved = Path(path).resolve(strict=False)
            if resolved not in folders:
                folders.append(resolved)
    return folders


@dataclass(frozen=True)
class MarkerFacts:
    total: int
    for_this_project: tuple[Path, ...]
    project_gone: tuple[Path, ...]
    project_adopted: tuple[Path, ...] = ()

    @property
    def removable(self) -> tuple[Path, ...]:
        return tuple(sorted(
            set(self.for_this_project) | set(self.project_gone) | set(self.project_adopted)
        ))


def read_marker_facts(project_root: Path | None = None, *, home: Path | None = None) -> MarkerFacts:
    """Dispatch markers left by earlier releases, and which of them are dead.

    Releases before 0.4.0 read a marker as "a dispatch is active". This one
    reads none. A marker is dead when the project it points at no longer
    exists, has adopted this release, or is the one being migrated to it. A
    marker for a project still on an earlier release is left alone.
    """
    from metaensemble.lib.file_events import leftover_marker_paths

    project_root = Path(project_root).resolve(strict=False) if project_root is not None else None
    mine: list[Path] = []
    gone: list[Path] = []
    adopted: list[Path] = []
    paths = leftover_marker_paths(home)
    for path in paths:
        data = _read_json(path) or {}
        raw = data.get("project_root")
        if not isinstance(raw, str) or not raw:
            state = data.get("state_dir")
            raw = str(Path(state).parent.parent) if isinstance(state, str) and state else ""
        if not raw:
            continue
        pointed = Path(raw).resolve(strict=False)
        if project_root is not None and pointed == project_root:
            mine.append(path)
        elif not pointed.exists():
            gone.append(path)
        elif is_adopted(pointed):
            adopted.append(path)
    return MarkerFacts(
        total=len(paths), for_this_project=tuple(mine), project_gone=tuple(gone),
        project_adopted=tuple(adopted),
    )


@dataclass(frozen=True)
class Findings:
    """Everything `migrate` reports before it changes anything."""

    project: Path
    state_dir: Path
    refusal: str | None
    adopted: bool
    legacy: bool
    unrecognized: bool
    has_state: bool
    ledger: LedgerFacts
    pending: int
    mirror_file: Path | None
    mirror_lines: int
    markers: MarkerFacts
    nearby: NearbyState
    journal: dict | None

    @property
    def migrated(self) -> bool:
        return bool(self.journal and self.journal.get("completed_at") and not self.journal.get("rolled_back_at"))

    @property
    def interrupted(self) -> bool:
        return bool(
            self.journal
            and not self.journal.get("completed_at")
            and not self.journal.get("rolled_back_at")
        )

    @property
    def needs_schema_change(self) -> bool:
        return self.ledger.readable and not self.ledger.schema_current

    @property
    def action(self) -> str:
        """What `migrate` would do here: one of
        `refuse`, `unrecognized`, `not-a-project`, `stray`, `resume`, `nothing`,
        `migrate`."""
        if self.refusal:
            return "refuse"
        if self.unrecognized:
            return "unrecognized"
        if self.interrupted:
            return "resume"
        if self.adopted:
            return "migrate" if self.needs_schema_change else "nothing"
        if self.legacy:
            return "migrate"
        return "stray" if self.has_state else "not-a-project"


def journal_path(project_root: Path) -> Path:
    return Path(project_root) / ".metaensemble" / JOURNAL_FILENAME


def inventory_path(project_root: Path) -> Path:
    return Path(project_root) / ".metaensemble" / INVENTORY_FILENAME


def _count_lines(path: Path) -> int:
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def inspect_project(project_root: Path, *, home: Path | None = None) -> Findings:
    """Read what is at `project_root`. Changes nothing."""
    project_root = Path(project_root).resolve(strict=False)
    state_dir = project_root / ".metaensemble" / "state"
    pending_dir = state_dir / "pending"
    pending = len(list(pending_dir.glob("*.json"))) if pending_dir.is_dir() else 0
    mirror = state_dir / "runs.jsonl"
    has_mirror = mirror.is_file()
    refusal = refuses_adoption(project_root)
    nearby = (
        NearbyState(strays=(), legacy_projects=(), complete=True)
        if refusal else find_nearby_state(project_root, home=home)
    )
    return Findings(
        project=project_root,
        state_dir=state_dir,
        refusal=refusal,
        adopted=is_adopted(project_root),
        legacy=has_legacy_adoption(project_root),
        unrecognized=has_unrecognized_adoption(project_root),
        has_state=state_dir.is_dir(),
        ledger=read_ledger_facts(state_dir / LEDGER_FILENAME),
        pending=pending,
        mirror_file=mirror if has_mirror else None,
        mirror_lines=_count_lines(mirror) if has_mirror else 0,
        markers=read_marker_facts(project_root, home=home),
        nearby=nearby,
        journal=_read_json(journal_path(project_root)),
    )


# --- The inventory of Runs recorded before this release ---------------------

LEGACY_CAVEATS = (
    "These Runs were recorded before this release and are kept exactly as they were written.",
    "The framework and runtime versions that wrote them were not recorded.",
    "An outcome of `ok` is what was read from the agent's last message. No check verified it.",
    "An end time may be the moment of a stop that did not end the Run.",
    "Token and tool counts were read from the transcript and may count one message several times.",
    "A Run recorded as `interrupted` may have gone on to finish.",
)


def build_inventory(db_path: Path, *, snapshot: Snapshot | None = None) -> dict:
    """List the Runs no release from this one on has written."""
    with closing(_connect_readonly(db_path)) as conn:
        columns = set(_table_columns(conn, "runs")) if "runs" in _user_tables(conn) else set()
        if not columns:
            rows: list[tuple] = []
        elif "writer_version" in columns:
            rows = conn.execute(
                "SELECT run_id, started_ts, outcome FROM runs WHERE writer_version IS NULL "
                "ORDER BY started_ts, run_id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT run_id, started_ts, outcome FROM runs ORDER BY started_ts, run_id"
            ).fetchall()
    by_outcome: dict[str, int] = {}
    for _run_id, _started, outcome in rows:
        by_outcome[str(outcome)] = by_outcome.get(str(outcome), 0) + 1
    return {
        "schema": 1,
        "written_at": _now().isoformat(),
        "written_by": _framework_version(),
        "what_this_is": "Runs in this project's Ledger that were recorded before the project moved to this release.",
        "how_to_select_them": "SELECT * FROM runs WHERE writer_version IS NULL",
        "provenance": {"framework_version": "unknown", "runtime_version": "unknown"},
        "count": len(rows),
        "first_started": rows[0][1] if rows else None,
        "last_started": rows[-1][1] if rows else None,
        "by_outcome": dict(sorted(by_outcome.items())),
        "read_with_care": list(LEGACY_CAVEATS),
        "snapshot": snapshot.path.name if snapshot is not None else None,
        "run_ids": [str(row[0]) for row in rows],
    }


# --- Migration ---------------------------------------------------------------


@dataclass
class MigrationResult:
    project: Path
    action: str                       # what was done: see `Findings.action`, plus `rolled-back`
    changed: bool = False
    resumed: bool = False
    snapshot: Path | None = None
    schema_changed: bool = False
    adoption_written: bool = False
    inventory: Path | None = None
    legacy_runs: int = 0
    markers_removed: int = 0
    notes: list[str] = field(default_factory=list)


# Called after each named step. Tests use it to stop a migration partway.
StepHook = Callable[[str], None]


def _load_journal(project_root: Path) -> dict:
    return _read_json(journal_path(project_root)) or {}


def _save_journal(project_root: Path, journal: dict) -> None:
    _write_json(journal_path(project_root), journal)


def _step_done(journal: dict, name: str) -> bool:
    step = journal.get("steps", {}).get(name)
    return isinstance(step, dict) and step.get("state") in {"done", "skipped"}


def _apply_schema(db_path: Path) -> None:
    from metaensemble.lib.ledger import Ledger, canonical_migration_sql

    ledger = Ledger(db_path=db_path)
    try:
        ledger.initialize(canonical_migration_sql())
    finally:
        ledger.close()


def _journal_snapshot(project_root: Path, journal: dict) -> Snapshot | None:
    """The snapshot the journal recorded, checked, or None when there is none."""
    step = journal.get("steps", {}).get("snapshot")
    if not isinstance(step, dict) or step.get("state") != "done" or not step.get("path"):
        return None
    return verify_snapshot(project_root / ".metaensemble" / str(step["path"]))


def migrate_project(
    project_root: Path,
    *,
    home: Path | None = None,
    after_step: StepHook | None = None,
) -> MigrationResult:
    """Move a project adopted by an earlier release to this one.

    In order: snapshot the Ledger and prove the snapshot restores; bring the
    Ledger's tables up to date; write the adoption record; write the inventory
    of the Runs recorded so far; remove dispatch markers that point at this
    project or at folders that no longer exist. Each step is noted in a
    journal as it completes, so a run that is interrupted is picked up where
    it stopped. If the Ledger cannot be brought up to date, the snapshot is put
    back and the project is left as it was.

    Running it again on a migrated project changes nothing.
    """
    project_root = Path(project_root).resolve(strict=False)
    findings = inspect_project(project_root, home=home)
    action = findings.action
    result = MigrationResult(project=project_root, action=action, legacy_runs=findings.ledger.legacy_runs)

    if action == "refuse":
        raise MigrationError(f"{findings.refusal}")
    if action == "unrecognized":
        raise MigrationError(
            f"{project_root} {unrecognized_adoption_reason(project_root)}. It is left "
            "as it is. Run `metaensemble adopt` there if you trust the folder."
        )
    if action == "not-a-project":
        raise MigrationError(
            f"{project_root} has not adopted MetaEnsemble, so there is nothing to migrate. "
            "Run `metaensemble adopt` there to adopt it."
        )
    if action == "stray":
        raise MigrationError(
            f"{project_root} has a state folder and was never adopted. It is left as it is. "
            "If it should be a project, run `metaensemble adopt` there."
        )
    if findings.ledger.exists and not findings.ledger.readable:
        raise MigrationError(
            f"the Ledger at {findings.ledger.path} cannot be read ({findings.ledger.error}). Nothing was changed."
        )
    if action == "nothing":
        return result

    def step(name: str) -> None:
        if after_step is not None:
            after_step(name)

    journal = _load_journal(project_root)
    if journal.get("completed_at") or journal.get("rolled_back_at"):
        journal = {}  # a finished or undone migration; this is a new one
    result.resumed = bool(journal)
    journal.setdefault("schema", 1)
    journal.setdefault("to", _framework_version())
    journal.setdefault("started_at", _now().isoformat())
    journal.setdefault("was_adopted", findings.adopted)
    journal.setdefault("steps", {})
    steps: dict = journal["steps"]
    _save_journal(project_root, journal)
    result.changed = True

    db_path = findings.state_dir / LEDGER_FILENAME
    discard_partial_snapshots(snapshots_root(findings.state_dir))

    # 1. Snapshot. A resumed run uses the snapshot the first run took, so
    # that it is still the project as it was before anything changed.
    schema_touched = (steps.get("schema") or {}).get("state") in {"started", "done", "failed"}
    snapshot: Snapshot | None = None
    recorded = steps.get("snapshot") or {}
    if recorded.get("state") == "done":
        try:
            snapshot = _journal_snapshot(project_root, journal)
        except SnapshotError as exc:
            if schema_touched:
                recorded["unusable"] = str(exc)
                result.notes.append(
                    f"The snapshot taken before the interruption can no longer be used ({exc}). "
                    "The migration is completed without it and cannot be rolled back to that point."
                )
            else:
                steps.pop("snapshot")  # nothing has changed yet: take it again
                recorded = {}
    if recorded.get("state") not in {"done", "skipped"}:
        if not findings.ledger.exists:
            steps["snapshot"] = {"state": "skipped", "why": "the project had no Ledger"}
        else:
            try:
                snapshot = take_snapshot(findings.state_dir, reason="before-migrate")
            except (SnapshotError, sqlite3.Error) as exc:
                raise MigrationError(f"no snapshot could be taken, so nothing was changed: {exc}") from exc
            steps["snapshot"] = {
                "state": "done",
                "path": f"{SNAPSHOTS_DIRNAME}/{snapshot.path.name}",
                "runs": snapshot.runs,
            }
        _save_journal(project_root, journal)
    result.snapshot = snapshot.path if snapshot is not None else None
    step("snapshot")

    # 2. The Ledger's tables.
    if not _step_done(journal, "schema"):
        baseline = snapshot
        steps["schema"] = {"state": "started"}
        _save_journal(project_root, journal)
        try:
            findings.state_dir.mkdir(parents=True, exist_ok=True)
            _apply_schema(db_path)
            step("schema-applied")
            facts = read_ledger_facts(db_path)
            if not facts.schema_current:
                raise MigrationError(
                    "the Ledger's tables are still not up to date: " + "; ".join(facts.schema_gaps or (facts.error or "",))
                )
            if baseline is not None:
                kept = read_digest(db_path, columns=baseline.digest.columns())
                lost = _restricted(baseline.digest).differences(kept, compare_schema=False)
                if lost:
                    raise MigrationError("the migrated Ledger does not hold what the snapshot holds: " + "; ".join(lost))
        except Exception as exc:
            restored = False
            if baseline is not None:
                try:
                    _restore_ledger(baseline.db_path, db_path)
                    restored = not baseline.digest.differences(read_digest(db_path))
                except Exception:  # nosec B110 - reported just below
                    restored = False
            steps["schema"] = {"state": "failed", "error": str(exc), "restored": restored}
            _save_journal(project_root, journal)
            if baseline is None:
                raise MigrationError(f"the Ledger could not be brought up to date: {exc}") from exc
            if restored:
                raise MigrationError(
                    f"the Ledger could not be brought up to date ({exc}). The snapshot was put back and the "
                    f"project is as it was. Snapshot: {baseline.path}"
                ) from exc
            raise MigrationError(
                f"the Ledger could not be brought up to date ({exc}), and putting the snapshot back did not "
                f"succeed. The snapshot is intact at {baseline.path}; restore it with "
                f"`metaensemble restore {baseline.path}`."
            ) from exc
        changed = baseline is None or baseline.digest.schema_sha256 != read_digest(db_path).schema_sha256
        steps["schema"] = {"state": "done", "changed": changed}
        _save_journal(project_root, journal)
    result.schema_changed = bool(steps["schema"].get("changed"))
    step("schema")

    # 3. The adoption record.
    if not _step_done(journal, "adoption"):
        existed = is_adopted(project_root)
        write_adoption(project_root)
        steps["adoption"] = {"state": "done", "created": not existed}
        _save_journal(project_root, journal)
    result.adoption_written = bool(steps["adoption"].get("created"))
    step("adoption")

    # 4. The inventory of Runs recorded before this release.
    if not _step_done(journal, "inventory"):
        target = inventory_path(project_root)
        if journal.get("was_adopted") and not read_ledger_facts(db_path).legacy_runs:
            steps["inventory"] = {"state": "skipped", "why": "no Run was recorded before this release"}
        else:
            created = False
            if not target.exists():
                _write_json(target, build_inventory(db_path, snapshot=snapshot))
                created = True
            steps["inventory"] = {"state": "done", "created": created, "path": INVENTORY_FILENAME}
        _save_journal(project_root, journal)
    if steps["inventory"].get("state") == "done":
        result.inventory = inventory_path(project_root)
    step("inventory")

    # 5. Dead dispatch markers.
    if not _step_done(journal, "markers"):
        removed = 0
        for path in read_marker_facts(project_root, home=home).removable:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        steps["markers"] = {"state": "done", "removed": removed}
        _save_journal(project_root, journal)
    result.markers_removed = int(steps["markers"].get("removed") or 0)
    step("markers")

    journal["completed_at"] = _now().isoformat()
    _save_journal(project_root, journal)
    return result


def _restricted(digest: LedgerDigest) -> LedgerDigest:
    """The same digest without the table definitions, for comparing contents."""
    return LedgerDigest(tables=dict(digest.tables), schema_sha256="")


@dataclass(frozen=True)
class RollbackResult:
    project: Path
    restore: RestoreResult | None
    adoption_removed: bool
    inventory_removed: bool
    journal_kept_at: Path | None


def rollback_migration(project_root: Path) -> RollbackResult:
    """Undo a migration: put the snapshot it took back, and remove what it added.

    The Ledger as it is now is snapshotted first, so the Runs recorded since
    the migration are kept, outside the restored Ledger.
    """
    project_root = Path(project_root).resolve(strict=False)
    journal = _load_journal(project_root)
    if not journal or journal.get("rolled_back_at"):
        raise MigrationError(f"{project_root} has no migration to roll back.")
    steps = journal.get("steps", {})
    state_dir = project_root / ".metaensemble" / "state"

    restore: RestoreResult | None = None
    snapshot_step = steps.get("snapshot") or {}
    if snapshot_step.get("state") == "done":
        try:
            restore = restore_snapshot(state_dir, project_root / ".metaensemble" / str(snapshot_step["path"]))
        except SnapshotError as exc:
            raise MigrationError(f"the migration's snapshot cannot be restored: {exc}. Nothing was changed.") from exc
    elif (steps.get("schema") or {}).get("state") in {"started", "done", "failed"} and snapshot_step.get("state") != "skipped":
        raise MigrationError(
            "this migration has no snapshot to go back to. Nothing was changed. "
            "Use `metaensemble backup --list` to see the snapshots this project has."
        )

    adoption_removed = False
    if (steps.get("adoption") or {}).get("created") and not journal.get("was_adopted"):
        adoption_removed = remove_adoption(project_root)
    inventory_removed = False
    if (steps.get("inventory") or {}).get("created"):
        try:
            inventory_path(project_root).unlink()
            inventory_removed = True
        except FileNotFoundError:
            pass

    journal["rolled_back_at"] = _now().isoformat()
    kept_at: Path | None = None
    if restore is not None:
        kept_at = restore.snapshot.path / "migration-rolled-back.json"
        _write_json(kept_at, journal)
        try:
            journal_path(project_root).unlink()
        except FileNotFoundError:
            pass
    else:
        _save_journal(project_root, journal)
        kept_at = journal_path(project_root)
    return RollbackResult(
        project=project_root,
        restore=restore,
        adoption_removed=adoption_removed,
        inventory_removed=inventory_removed,
        journal_kept_at=kept_at,
    )


def snapshot_before_schema_change(project_root: Path) -> Snapshot | None:
    """Snapshot a Ledger that this release is about to bring up to date.

    For the commands that open an existing Ledger outside `migrate`. Returns
    None when there is no Ledger or its tables are already current.
    """
    state_dir = Path(project_root) / ".metaensemble" / "state"
    facts = read_ledger_facts(state_dir / LEDGER_FILENAME)
    if not facts.exists or facts.schema_current:
        return None
    if not facts.readable:
        raise SnapshotError(f"the Ledger at {facts.path} cannot be read ({facts.error})")
    return take_snapshot(state_dir, reason="before-upgrade")


# --- Reports ----------------------------------------------------------------


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def render_findings(findings: Findings) -> str:
    """The report `migrate` prints before it changes anything."""
    lines = [f"Project: {findings.project}"]
    record = read_adoption(findings.project)
    if record is not None and findings.unrecognized:
        lines.append("  Adoption record: present, and not made on this machine. The hooks do not act here.")
    elif record is not None:
        lines.append(f"  Adoption record: present (adopted {record.adopted_at[:10]}, version {record.framework_version})")
    elif findings.legacy:
        lines.append(f"  Adoption record: none. Adopted by an earlier release (`{LEGACY_ADOPTION_FILENAME}` is present).")
    else:
        lines.append("  Adoption record: none")

    ledger = findings.ledger
    if not ledger.exists:
        lines.append("  Ledger: none")
    elif not ledger.readable:
        lines.append(f"  Ledger: cannot be read ({ledger.error})")
    else:
        span = ""
        if ledger.first_started and ledger.last_started:
            span = f", {ledger.first_started[:10]} to {ledger.last_started[:10]}"
        lines.append(f"  Ledger: {_plural(ledger.runs, 'Run')}{span}")
        if ledger.by_outcome:
            lines.append("    by outcome: " + ", ".join(f"{k} {v}" for k, v in ledger.by_outcome.items()))
        lines.append(f"    recorded before this release: {ledger.legacy_runs}")
        if ledger.schema_current:
            lines.append("    tables: up to date")
        else:
            lines.append(f"    tables: {_plural(len(ledger.schema_gaps), 'change')} to apply")
            for gap in ledger.schema_gaps[:6]:
                lines.append(f"      - {gap}")
            if len(ledger.schema_gaps) > 6:
                lines.append(f"      - and {len(ledger.schema_gaps) - 6} more")
    lines.append(f"  Runs still pending: {findings.pending}")
    if findings.mirror_file is not None:
        lines.append(
            f"  `runs.jsonl`: {_plural(findings.mirror_lines, 'line')}. Earlier releases wrote this copy of each Run. "
            "It is no longer written and is left as it is."
        )
    markers = findings.markers
    if markers.total:
        lines.append(
            f"  Dispatch markers left by earlier releases: {markers.total} on this machine, "
            f"{len(markers.for_this_project)} for this project, {len(markers.project_gone)} for folders that no longer exist"
        )
    nearby = findings.nearby
    if nearby.strays:
        lines.append(f"  State folders in places that never adopted the framework: {len(nearby.strays)}")
        for stray in nearby.strays:
            if stray.runs:
                held = f"holds {_plural(stray.runs, 'Run')}"
            elif stray.has_ledger and stray.runs is None:
                held = "holds a Ledger that cannot be read"
            else:
                held = "holds no Runs"
            if stray.unrecognized:
                held += "; carries an adoption record that does not count there"
            lines.append(f"    - {stray.path}  ({stray.where}; {held})")
        lines.append("    These are reported only. Nothing in them is changed or removed.")
    if nearby.legacy_projects:
        lines.append(f"  Other projects adopted by an earlier release: {len(nearby.legacy_projects)}")
        for path in nearby.legacy_projects:
            lines.append(f"    - {path}")
    if not nearby.complete:
        lines.append("  The search inside this project stopped at its limit; deeper folders were not looked at.")
    return "\n".join(lines)


def render_plan(findings: Findings) -> str:
    """What `migrate` would do, in the order it would do it."""
    action = findings.action
    if action == "refuse":
        return f"Nothing to do: {findings.refusal}."
    if action == "unrecognized":
        return (
            f"Nothing to do: this folder {unrecognized_adoption_reason(findings.project)}, "
            "so it is not acted on. Run `metaensemble adopt` here if you trust the folder."
        )
    if action == "not-a-project":
        return "Nothing to do: this folder has not adopted MetaEnsemble. Run `metaensemble adopt` to adopt it."
    if action == "stray":
        return (
            "Nothing to do: this folder has a state folder and was never adopted. It is left as it is. "
            "If it should be a project, run `metaensemble adopt` here."
        )
    if action == "nothing":
        if findings.migrated:
            return f"Nothing to do: this project was migrated on {str(findings.journal.get('completed_at'))[:10]}."
        return "Nothing to do: this project is adopted and its Ledger is up to date."
    steps: list[str] = []
    if findings.ledger.exists:
        steps.append("Snapshot the Ledger through SQLite's backup interface, compare it with the Ledger, and restore it in a scratch folder to prove it can be.")
        if findings.needs_schema_change:
            steps.append("Bring the Ledger's tables up to date. Every Run already recorded is kept as it is.")
    else:
        steps.append("Create the Ledger.")
    if not findings.adopted:
        steps.append("Write the adoption record, so the hooks act in this folder.")
    steps.append(f"Write an inventory of the {_plural(findings.ledger.legacy_runs, 'Run')} recorded before this release.")
    if findings.markers.removable:
        steps.append(f"Remove {_plural(len(findings.markers.removable), 'dispatch marker')} that no longer mean anything.")
    head = "An earlier run was interrupted. It would be completed:" if action == "resume" else "Would do, in this order:"
    return head + "\n" + "\n".join(f"  {index}. {text}" for index, text in enumerate(steps, start=1))
