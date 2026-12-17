"""Which projects a session has dispatches in flight in.

A dispatch can target a project other than the one the session sits in, when
the prompt names it with `[project: ...]`. Later events of that dispatch (the
result, a stop, the end of the turn) carry the session's working directory,
not the named project, so they need a way back to the pending record.

This index is that way back and nothing more: a user-level list of project
state directories per session. It is a lookup hint. It never authorizes a
write and is never read as evidence that anything is running, so a leftover
entry is harmless: it points at a state directory, and if no pending record
is there, nothing happens.
"""
from __future__ import annotations

import json
from pathlib import Path


def _index_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".metaensemble" / "state" / "sessions"


def _index_path(session_id: str, home: Path | None = None) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in session_id) or "unknown"
    return _index_dir(home) / f"{safe}.json"


def state_dirs(session_id: str, *, home: Path | None = None) -> list[Path]:
    """Project state directories this session has launched dispatches in."""
    if not session_id:
        return []
    try:
        data = json.loads(_index_path(session_id, home).read_text())
    except (OSError, ValueError):
        return []
    raw = data.get("state_dirs") if isinstance(data, dict) else None
    return [Path(x) for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def _write(session_id: str, dirs: list[Path], home: Path | None) -> None:
    path = _index_path(session_id, home)
    if not dirs:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"state_dirs": [str(d) for d in dirs]}))
    tmp.replace(path)


def add(session_id: str, state_dir: Path, *, home: Path | None = None) -> None:
    """Remember that this session launched a dispatch in `state_dir`."""
    if not session_id:
        return
    resolved = Path(state_dir).resolve(strict=False)
    dirs = state_dirs(session_id, home=home)
    if resolved not in dirs:
        _write(session_id, [*dirs, resolved], home)


def discard(session_id: str, state_dir: Path, *, home: Path | None = None) -> None:
    """Forget one project for this session, once nothing is in flight there."""
    if not session_id:
        return
    resolved = Path(state_dir).resolve(strict=False)
    dirs = state_dirs(session_id, home=home)
    if resolved in dirs:
        _write(session_id, [d for d in dirs if d != resolved], home)


def clear(session_id: str, *, home: Path | None = None) -> None:
    """Forget the session entirely."""
    if session_id:
        _write(session_id, [], home)
