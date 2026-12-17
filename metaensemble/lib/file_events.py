"""File-tool provenance for MetaEnsemble Runs.

MetaEnsemble records file-tool events directly from Write/Edit/MultiEdit/
NotebookEdit hooks and merges them into the Run row when the Run is written.
Each event is stored under the runtime's id for the subagent that made the
call, so a Run's files are exactly the ones its own subagent wrote.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


FILE_TOOL_NAMES = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


@dataclass(frozen=True)
class FileToolEvent:
    ts: str
    session_id: str
    run_id: str | None
    tool_name: str
    path: str
    rel_path: str | None
    cwd: str
    # The runtime's id for the subagent that made the call. A tool call made
    # by the main session carries none and is never recorded as a Run's file.
    agent_id: str | None = None


def user_active_dispatch_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".metaensemble" / "state" / "active-dispatches"


def _safe_name(value: str) -> str:
    return value.replace("/", "_")


def leftover_marker_paths(home: Path | None = None) -> list[Path]:
    """Dispatch markers written by releases before 0.4.0.

    Those releases kept a marker per session and per background agent under
    the user-level state directory, and read it as "a dispatch is active".
    Nothing writes or reads them now; `metaensemble migrate` removes them.
    """
    directory = user_active_dispatch_dir(home)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.json"))


def resolve_tool_paths(tool_name: str, tool_input: dict[str, Any] | None) -> tuple[str, ...]:
    """Extract file paths from a Claude Code file-tool input payload."""
    if tool_name not in FILE_TOOL_NAMES or not isinstance(tool_input, dict):
        return ()
    if tool_name in {"Write", "Edit", "MultiEdit"}:
        raw = tool_input.get("file_path") or tool_input.get("path")
        return (str(raw),) if raw else ()
    if tool_name == "NotebookEdit":
        raw = tool_input.get("notebook_path") or tool_input.get("file_path") or tool_input.get("path")
        return (str(raw),) if raw else ()
    return ()


def resolve_against_cwd(raw_path: str, cwd: Path) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = cwd / p
    return p.resolve(strict=False)


def is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve(strict=False))
        return True
    except ValueError:
        return False


def file_events_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "file-events"


def _coerce_event(data: dict[str, Any]) -> FileToolEvent | None:
    try:
        return FileToolEvent(
            ts=data["ts"],
            session_id=data.get("session_id") or "",
            run_id=data.get("run_id"),
            tool_name=data["tool_name"],
            path=data["path"],
            rel_path=data.get("rel_path"),
            cwd=data.get("cwd") or "",
            agent_id=data.get("agent_id"),
        )
    except (KeyError, TypeError):
        return None


# --- File events keyed by the subagent that made them -----------------------
#
# A tool call made by a subagent carries the runtime's `agent_id`. Events are
# stored under that id, so a Run's files are exactly the ones its own subagent
# wrote: never the main session's, never a sibling's, and never anything that
# merely happened in the same time window.

def agent_events_path(state_dir: Path, agent_id: str) -> Path:
    return file_events_dir(state_dir) / f"agent-{_safe_name(agent_id)}.jsonl"


def append_agent_file_event(state_dir: Path, event: FileToolEvent) -> Path:
    if not event.agent_id:
        raise ValueError("append_agent_file_event requires event.agent_id")
    target = agent_events_path(state_dir, event.agent_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a") as f:
        f.write(json.dumps(asdict(event)) + "\n")
    return target


def read_agent_file_events(state_dir: Path, agent_id: str | None) -> tuple[FileToolEvent, ...]:
    """Every file event recorded for one subagent, de-duplicated, in order."""
    if not agent_id:
        return ()
    path = agent_events_path(state_dir, agent_id)
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ()
    seen: set[tuple[str, str, str]] = set()
    events: list[FileToolEvent] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            event = _coerce_event(json.loads(line))
        except json.JSONDecodeError:
            continue
        if event is None:
            continue
        key = (event.tool_name, event.path, event.ts)
        if key not in seen:
            seen.add(key)
            events.append(event)
    return tuple(events)


def clear_agent_file_events(state_dir: Path, agent_id: str | None) -> None:
    if not agent_id:
        return
    try:
        agent_events_path(state_dir, agent_id).unlink()
    except OSError:
        pass
