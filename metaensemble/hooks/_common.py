"""Shared utilities for MetaEnsemble hooks.

Per PERFORMANCE.md §3 R7, hooks are fast (<100ms p95), idempotent, and
free of model calls and network I/O. They share state-directory location
and error-logging behavior through this module so each hook script stays
small and single-purpose.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# --- Project resolution ----------------------------------------------------
#
# A hook acts for the adopted project it belongs to, found by one rule
# (`metaensemble.lib.project.resolve_project`). With no adopted project a hook
# writes no project state at all: it answers "continue" and exits.

from metaensemble.lib.project import (  # noqa: E402
    STATE_DIR_ENV,
    ProjectContext,
    resolve_project,
)


class NoProject(RuntimeError):
    """Raised when project state is asked for outside an adopted project."""


_ACTIVE: ProjectContext | None = None


def activate(payload: dict[str, Any] | None) -> ProjectContext | None:
    """Resolve the adopted project for this hook invocation and remember it.

    Every hook calls this first. A None result means "no adopted project":
    the hook must not create or change anything under a project folder.
    """
    global _ACTIVE
    _ACTIVE = resolve_project(payload)
    return _ACTIVE


def deactivate() -> None:
    """Forget the project of the invocation that just finished."""
    global _ACTIVE
    _ACTIVE = None


def current_project() -> ProjectContext | None:
    """The project of the running hook, else the one the process sits in."""
    if _ACTIVE is not None:
        return _ACTIVE
    return resolve_project(None)


def state_dir() -> Path:
    """Return the adopted project's `.metaensemble/state/` directory.

    Honors `METAENSEMBLE_STATE_DIR` for tests and custom deployments. Raises
    `NoProject` outside an adopted project, so no caller can create state in
    a folder that never adopted the framework.
    """
    override = os.environ.get(STATE_DIR_ENV)
    if override:
        return Path(override)
    ctx = current_project()
    if ctx is None:
        raise NoProject(_no_project_message())
    return ctx.state_dir


def _no_project_message() -> str:
    """Why there is no project here, and the command that would change that."""
    from metaensemble.lib.project import find_legacy_root

    try:
        legacy = find_legacy_root(Path.cwd()) or find_legacy_root(os.environ.get("CLAUDE_PROJECT_DIR"))
    except OSError:
        legacy = None
    if legacy is not None:
        return (
            f"`{legacy}` was adopted by an earlier version of MetaEnsemble and has not been "
            "migrated (run `metaensemble migrate` in that folder)"
        )
    return (
        "not inside a project that has adopted MetaEnsemble "
        "(run `metaensemble adopt` in the project root)"
    )


def project_root() -> Path:
    """Return the adopted project's root folder. Raises `NoProject` outside one."""
    ctx = current_project()
    if ctx is None:
        raise NoProject(_no_project_message())
    return ctx.root


def project_root_from_payload(payload: dict[str, Any]) -> Path | None:
    """The project a hook payload belongs to, or None. Kept for callers that
    only need the root."""
    ctx = resolve_project(payload)
    return ctx.root if ctx is not None else None


def state_dir_for_payload(payload: dict[str, Any]) -> Path:
    """Return the state dir of the project a hook payload belongs to.

    Raises `NoProject` when the payload belongs to no adopted project.
    """
    ctx = resolve_project(payload)
    if ctx is None:
        raise NoProject("hook payload does not belong to an adopted project")
    return ctx.state_dir


def db_path() -> Path:
    return state_dir() / "department.db"


def db_path_for_state(run_state_dir: Path) -> Path:
    return Path(run_state_dir) / "department.db"


def user_log_path() -> Path:
    """The user-level hook log, used when no adopted project is in play."""
    return Path.home() / ".metaensemble" / "hooks" / "log.jsonl"


def hooks_log_path() -> Path:
    """Where hook errors are logged: the adopted project's log, else the user's.

    Never a folder that has not adopted the framework.
    """
    try:
        ctx = current_project()
    except Exception:
        ctx = None
    override = os.environ.get(STATE_DIR_ENV)
    if override:
        return Path(override).parent / "hooks" / "log.jsonl"
    if ctx is not None:
        return ctx.hooks_log_path
    return user_log_path()


def migration_sql() -> str:
    """Return the canonical migration script text. Idempotent to apply."""
    from metaensemble.lib.ledger import canonical_migration_sql

    return canonical_migration_sql()


# --- Stdin / stdout JSON contract -----------------------------------------

def read_input() -> dict[str, Any]:
    """Read hook input from stdin as JSON. Returns {} if stdin is empty."""
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        log_error("invalid-stdin-json", str(exc), {"raw": raw[:500]})
        return {}


def emit(payload: dict[str, Any]) -> None:
    """Write a JSON object to stdout. The agent runtime parses it as the hook's response."""
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


# --- Error logging --------------------------------------------------------

def log_error(kind: str, message: str, context: dict[str, Any] | None = None) -> None:
    """Append a structured error record to `.metaensemble/hooks/log.jsonl`.

    Hooks never block on logging failures — if the log write itself fails,
    we silently swallow it, because a stuck hook is worse than a missed
    log entry (PERFORMANCE.md §3 R7).
    """
    try:
        log_file = hooks_log_path()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            "message": message,
            "context": context or {},
        }
        with log_file.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:  # nosec B110
        # Hooks must remain non-blocking when the diagnostic sink itself
        # fails; raising here would turn a missed log line into a user-visible
        # hook failure.
        pass


# --- Window-id derivation -------------------------------------------------

def current_window_id(at: datetime | None = None) -> str:
    """Return the 5-hour window bucket for the given moment.

    Buckets align to 5-hour blocks starting at 00:00 UTC each day.
    Format: `YYYY-MM-DDTHH` where HH is the start of the bucket.
    """
    now = at or datetime.now(timezone.utc)
    bucket_start = (now.hour // 5) * 5
    return f"{now.year:04d}-{now.month:02d}-{now.day:02d}T{bucket_start:02d}"
