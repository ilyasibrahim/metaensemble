#!/usr/bin/env python3
"""File-tool hook — enforces the project boundary and records file provenance.

Handles Write/Edit/MultiEdit/NotebookEdit.

The runtime says who made a tool call: a call made by a subagent carries an
`agent_id`, and a call made by the main session carries none. Everything
here follows from that one fact, with no markers and no time windows.

- **A subagent's write** is checked against the project it was dispatched in
  (PreToolUse): a path outside that project is refused. On success
  (PostToolUse) the write is recorded under the subagent's id, so a Run's
  files are exactly the ones its own subagent wrote.
- **The main session's write** is not restricted by the boundary and is never
  recorded as a Run's file. One rule applies to it: while a typed dispatch
  command is being handled and no dispatch is in flight, the Coordinator may
  write only Manifests and reports, so that the work itself goes through an
  Executor and is recorded.

Outside an adopted project the hook does nothing.
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from metaensemble.hooks._common import activate, deactivate, emit, log_error, read_input  # noqa: E402
from metaensemble.lib.file_events import (  # noqa: E402
    FileToolEvent,
    append_agent_file_event,
    is_within,
    resolve_against_cwd,
    resolve_tool_paths,
)
from metaensemble.lib.lifecycle import (  # noqa: E402
    candidate_state_dirs,
    find_by_agent,
    project_root_of,
    session_pendings,
)
from metaensemble.lib.overlaps import (  # noqa: E402
    protected_overlap_for_path,
    report_root_for_project,
)
from metaensemble.lib.project import payload_cwd  # noqa: E402
from metaensemble.lib.runtime_state import _encode_cwd_for_runtime  # noqa: E402


def _payload_cwd(payload: dict) -> Path:
    return payload_cwd(payload)


def _tool_failed(payload: dict) -> bool:
    """True when the runtime marked the tool call as an error.

    PostToolUse fires for calls that ran; a failed call is reported through
    its `is_error` flag. The text of the response is not searched: a file
    whose content mentions "failed" was still written.
    """
    response = payload.get("tool_response")
    if response is None:
        response = payload.get("tool_output")
    return isinstance(response, dict) and bool(response.get("is_error"))


# --- Is a typed dispatch command being handled? -----------------------------

_COMMAND_TAG = "<command-name>/dispatch</command-name>"
_EXPANDED_COMMAND = ("ARGUMENTS:", "When the Principal invokes `/dispatch", "Coordinator protocol")


def _typed_text(record: dict) -> str | None:
    """The text a user-role transcript record carries, if a person or a
    command produced it. Tool results are user-role records too, and are not
    typed text: a file whose content happens to contain the command's name
    must never read as the command."""
    if record.get("type") != "user" or "toolUseResult" in record:
        return None
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(item, dict) and item.get("type") == "tool_result" for item in content):
            return None
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return "\n".join(parts) if parts else None
    return None


def _recent_user_texts(transcript_path: str | None) -> tuple[str, ...]:
    if not transcript_path:
        return ()
    path = Path(transcript_path)
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ()
    out: list[str] = []
    for line in reversed(lines[-200:]):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        text = _typed_text(record)
        if text is None:
            continue
        out.append(text)
        if len(out) >= 20:
            break
    return tuple(out)


def _looks_like_dispatch_command(payload: dict) -> bool:
    for text in _recent_user_texts(payload.get("transcript_path")):
        if _COMMAND_TAG in text:
            return True
        if all(piece in text for piece in _EXPANDED_COMMAND):
            return True
    return False


# --- What the Coordinator may write while handling a dispatch command -------


def _is_allowed_coordinator_write(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root.resolve(strict=False))
    except ValueError:
        return False
    parts = rel.parts
    if len(parts) >= 3 and parts[:2] == (".metaensemble", "manifests"):
        return True
    report_root = root / report_root_for_project(root)
    return path.suffix.lower() == ".md" and is_within(
        path.resolve(strict=False),
        report_root.resolve(strict=False),
    )


def _claude_project_state_dirs(cwd: Path, root: Path) -> tuple[Path, ...]:
    """Claude Code runtime state dirs that belong to this project.

    The boundary guard should not block Claude Code from updating its own
    per-project transcript/memory state. Scope this carve-out to the current
    cwd and the project root rather than all of `~/.claude/projects`.
    """
    base = Path.home() / ".claude" / "projects"
    dirs = [
        base / _encode_cwd_for_runtime(cwd),
        base / _encode_cwd_for_runtime(root),
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        resolved = d.resolve(strict=False)
        key = str(resolved)
        if key not in seen:
            seen.add(key)
            out.append(resolved)
    return tuple(out)


def _is_allowed_claude_project_state_write(path: Path, cwd: Path, root: Path) -> bool:
    resolved = path.resolve(strict=False)
    return any(is_within(resolved, d) for d in _claude_project_state_dirs(cwd, root))


def _temp_dirs() -> tuple[Path, ...]:
    """Scratch locations. A file there is not a change to any project."""
    out: list[Path] = []
    for raw in (tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/tmp"):  # nosec B108
        resolved = Path(raw).resolve(strict=False)
        if resolved not in out:
            out.append(resolved)
    return tuple(out)


def _is_scratch_write(path: Path, project_root: Path) -> bool:
    """True for a path under a system temp directory that the project is not in.

    A project that itself lives under the temp directory gets no exemption:
    there, "under temp" says nothing about being outside the project.
    """
    resolved = path.resolve(strict=False)
    root = project_root.resolve(strict=False)
    return any(is_within(resolved, d) and not is_within(root, d) for d in _temp_dirs())


# --- Blocks -----------------------------------------------------------------


def _emit_boundary_block(raw: str, resolved: Path, root: Path) -> int:
    emit({
        "continue": False,
        "stopReason": (
            "MetaEnsemble project boundary guard blocked a file edit outside "
            f"the project this Executor was dispatched in.\n\nRequested path: {raw}\n"
            f"Resolved path: {resolved}\nProject root: {root}\n\n"
            "An Executor writes inside its project (scratch files under the "
            "system temp directory are allowed). Dispatch a task whose file "
            "paths stay inside the project."
        ),
    })
    return 2


def _emit_overlap_ownership_block(path: Path, root: Path) -> int:
    surface = protected_overlap_for_path(root, path)
    metaensemble_surface = surface.metaensemble_surface if surface else "MetaEnsemble Ledger"
    emit({
        "continue": False,
        "stopReason": (
            "MetaEnsemble overlap ownership guard blocked a file edit to a "
            "project-maintained work-record surface assigned to MetaEnsemble.\n\n"
            f"Requested path: {path}\n"
            f"Project root: {root}\n"
            f"Overlap category: {surface.category if surface else 'unknown'}\n"
            f"Project surface: {surface.project_surface if surface else path}\n"
            f"MetaEnsemble surface: {metaensemble_surface}\n\n"
            "Change `.metaensemble/install-decisions.yaml` to "
            "`action: project_owned` or `action: dual` for this overlap if "
            "the manual document should still be maintained."
        ),
    })
    return 2


def _emit_direct_dispatch_edit_block(tool_name: str, root: Path) -> int:
    emit({
        "continue": False,
        "stopReason": (
            "MetaEnsemble dispatch protocol blocked a direct file edit. "
            f"`{tool_name}` was invoked while handling `/dispatch`, but no "
            "active Task/Agent Run was present.\n\n"
            f"Project root: {root}\n\n"
            "The Coordinator must spawn an Executor via Task/Agent so the "
            "Run is recorded in the Ledger with files touched and tool use."
        ),
    })
    return 2


# --- The hook ---------------------------------------------------------------


def _subagent_project(dirs, session_id: str, agent_id: str, ctx):
    """The project a subagent's write belongs to: `(root, state_dir)` or `(None, None)`.

    A background dispatch is bound to its subagent, so its own project is
    known. A dispatch the session is waiting on is not bound until its result
    arrives; if the session has dispatches waiting in exactly one project,
    that is the project. Otherwise it is the project the hook resolved.
    """
    found = find_by_agent(dirs, agent_id)
    if found is not None:
        state_dir, pending = found
        return project_root_of(state_dir, pending), state_dir
    waiting = {
        (project_root_of(state_dir, pending), state_dir)
        for state_dir, pending in session_pendings(dirs, session_id)
        if not (pending.extra or {}).get("background")
    }
    if len(waiting) == 1:
        return next(iter(waiting))
    if ctx is not None:
        return ctx.root, ctx.state_dir
    return None, None


def run() -> int:
    try:
        return _run()
    finally:
        deactivate()


def _run() -> int:
    payload = read_input()
    tool_name = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}
    paths = resolve_tool_paths(tool_name, tool_input)
    if not paths:
        emit({"continue": True})
        return 0

    session_id = payload.get("session_id") or ""
    agent_id = payload.get("agent_id")
    hook_event = payload.get("hook_event_name") or ""
    cwd = _payload_cwd(payload)
    ctx = activate(payload)
    dirs = candidate_state_dirs(ctx.state_dir if ctx else None, session_id)

    if not agent_id:
        return _main_session_write(payload, tool_name, paths, cwd, ctx, dirs, session_id, hook_event)

    project_root, state_dir = _subagent_project(dirs, session_id, str(agent_id), ctx)
    if project_root is None or state_dir is None:
        emit({"continue": True})
        return 0

    inside: list[Path] = []
    for raw in paths:
        resolved = resolve_against_cwd(raw, cwd)
        if not is_within(resolved, project_root):
            if _is_allowed_claude_project_state_write(resolved, cwd, project_root) or _is_scratch_write(resolved, project_root):
                continue
            if hook_event == "PreToolUse":
                return _emit_boundary_block(raw, resolved, project_root)
            continue
        if hook_event == "PreToolUse" and protected_overlap_for_path(project_root, resolved) is not None:
            return _emit_overlap_ownership_block(resolved, project_root)
        inside.append(resolved)

    if hook_event == "PostToolUse" and not _tool_failed(payload):
        root = project_root.resolve(strict=False)
        for resolved in inside:
            try:
                rel = str(resolved.relative_to(root))
            except ValueError:
                rel = None
            try:
                append_agent_file_event(
                    state_dir,
                    FileToolEvent(
                        ts=datetime.now(timezone.utc).isoformat(),
                        session_id=session_id,
                        run_id=None,
                        tool_name=tool_name,
                        path=str(resolved),
                        rel_path=rel,
                        cwd=str(cwd),
                        agent_id=str(agent_id),
                    ),
                )
            except Exception as exc:
                log_error("file-event-record-failed", str(exc), {
                    "tool_name": tool_name,
                    "path": str(resolved),
                    "session_id": session_id,
                })

    emit({"continue": True})
    return 0


def _main_session_write(payload, tool_name, paths, cwd, ctx, dirs, session_id, hook_event) -> int:
    """A write by the main session: free of the boundary, never a Run's file."""
    if (
        ctx is not None
        and hook_event == "PreToolUse"
        and not session_pendings(dirs, session_id)
        and _looks_like_dispatch_command(payload)
    ):
        resolved = [resolve_against_cwd(raw, cwd) for raw in paths]
        if not all(
            _is_allowed_coordinator_write(p, ctx.root)
            or _is_allowed_claude_project_state_write(p, cwd, ctx.root)
            or _is_scratch_write(p, ctx.root)
            for p in resolved
        ):
            return _emit_direct_dispatch_edit_block(tool_name, ctx.root)
    emit({"continue": True})
    return 0


if __name__ == "__main__":
    sys.exit(run())
