"""Pending-Run sidecar storage.

The PreToolUse hook stamps a pending Run record on disk before the agent
runtime spawns the Task. PostToolUse reads the sidecar back, fills in
end-of-Run fields (ended_ts, tokens_out, outcome, deliverable_path), and
writes the completed Run to the Ledger.

Sidecars live under `<state>/pending/<run_id>.json`. Later lifecycle events
add what they observed to the record's `extra` (the runtime's agent id, a stop
attempt, a handed-back report, a gate result) until the Run is written.

The sidecar approach avoids extending the Ledger schema (which forbids
'pending' as an outcome) while still giving us the start-time and
estimated-budget fields we need at completion time.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


SIDECAR_SUFFIX = ".json"


@dataclass(frozen=True)
class PendingRun:
    """Everything pre_task records about a Run before it completes.

    `manifest_id` and `manifest_path` are populated when the Coordinator
    references a Manifest via the `[manifest: hm-...]` prompt marker.
    """

    run_id: str
    session_id: str
    executor_id: str
    task_id: str
    role_id: str
    model_tier: str
    started_ts: str
    window_id: str
    estimated_tokens_in: int
    manifest_id: str | None = None
    manifest_path: str | None = None
    brief_in_path: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def pending_dir(state_dir: Path) -> Path:
    """Resolve the sidecar directory under the project state root."""
    return Path(state_dir) / "pending"


def _sidecar_path(state_dir: Path, run_id: str) -> Path:
    return pending_dir(state_dir) / f"{run_id}{SIDECAR_SUFFIX}"


def write_pending(state_dir: Path, pending: PendingRun) -> Path:
    """Write a PendingRun JSON sidecar atomically. Returns the file path written."""
    target = _sidecar_path(state_dir, pending.run_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(asdict(pending), indent=2))
    tmp.replace(target)
    return target


def update_pending(state_dir: Path, run_id: str, **extra_updates: Any) -> PendingRun | None:
    """Merge keys into a pending Run's `extra` and rewrite it atomically.

    Later lifecycle events add what they observed to the pending record: the
    runtime's agent id, a stop attempt, a handed-back report, a gate result.
    A key set to None is removed. Returns the updated record, or None when the
    sidecar is gone, which means the Run was already written to the Ledger.
    """
    pending = read_pending(state_dir, run_id)
    if pending is None:
        return None
    extra = dict(pending.extra or {})
    for key, value in extra_updates.items():
        if value is None:
            extra.pop(key, None)
        else:
            extra[key] = value
    updated = PendingRun(**{**asdict(pending), "extra": extra})
    write_pending(state_dir, updated)
    return updated


def iter_pending(state_dir: Path) -> list[PendingRun]:
    """Every readable pending Run under one project state directory."""
    p = pending_dir(state_dir)
    if not p.exists():
        return []
    out: list[PendingRun] = []
    for entry in sorted(p.glob(f"*{SIDECAR_SUFFIX}")):
        pending = read_pending(state_dir, entry.stem)
        if pending is not None:
            out.append(pending)
    return out


def pendings_for_session(state_dir: Path, session_id: str) -> list[PendingRun]:
    """Pending Runs launched by one session, oldest first."""
    found = [p for p in iter_pending(state_dir) if p.session_id == session_id]
    return sorted(found, key=lambda p: (p.started_ts, p.run_id))


def pending_by_agent_id(state_dir: Path, agent_id: str) -> PendingRun | None:
    """The pending Run bound to a runtime agent id, if any."""
    if not agent_id:
        return None
    for pending in iter_pending(state_dir):
        if (pending.extra or {}).get("agent_id") == agent_id:
            return pending
    return None


def read_pending(state_dir: Path, run_id: str) -> PendingRun | None:
    """Read one PendingRun by run_id. Returns None if the sidecar is absent."""
    path = _sidecar_path(state_dir, run_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return _coerce_pending(data)


def pending_by_tool_use_id(state_dir: Path, tool_use_id: str) -> PendingRun | None:
    """Return the PendingRun whose stamp carries this tool_use_id.

    This is how a dispatch's result finds its Run. Keyed by tool_use_id, never
    by "the newest pending Run of the session", so two dispatches in flight in
    one session cannot swap results.
    """
    if not tool_use_id:
        return None
    p = pending_dir(state_dir)
    if not p.exists():
        return None
    for entry in p.glob(f"*{SIDECAR_SUFFIX}"):
        try:
            data = json.loads(entry.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if (data.get("extra") or {}).get("tool_use_id") == tool_use_id:
            pending = _coerce_pending(data)
            if pending is not None:
                return pending
    return None


def delete_pending(state_dir: Path, run_id: str) -> bool:
    """Delete a sidecar after the Run has been written to the Ledger.

    Returns True if a file was removed, False if no sidecar existed.
    """
    path = _sidecar_path(state_dir, run_id)
    if not path.exists():
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


def _coerce_pending(data: dict[str, Any]) -> PendingRun | None:
    """Build a PendingRun from a dict, tolerating extra/missing fields."""
    try:
        return PendingRun(
            run_id=data["run_id"],
            session_id=data["session_id"],
            executor_id=data["executor_id"],
            task_id=data["task_id"],
            role_id=data["role_id"],
            model_tier=data.get("model_tier", "sonnet"),
            started_ts=data["started_ts"],
            window_id=data["window_id"],
            estimated_tokens_in=int(data.get("estimated_tokens_in", 0)),
            manifest_id=data.get("manifest_id"),
            manifest_path=data.get("manifest_path"),
            brief_in_path=data.get("brief_in_path"),
            extra=data.get("extra") or {},
        )
    except (KeyError, ValueError, TypeError):
        return None
