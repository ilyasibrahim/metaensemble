"""Which project a hook or command belongs to.

A project has adopted MetaEnsemble when `<project>/.metaensemble/adoption.json`
exists, is valid, and was written on this machine. Nothing else counts: not a
`state/` folder, not the inspection's `install-decisions.yaml`. Only
`metaensemble adopt` and `metaensemble migrate` write the record, and
`metaensemble unadopt` removes it.

"Written on this machine" is checked against a list the user keeps under
`~/.metaensemble/`. A record that arrives some other way, inside a cloned
repository or a copied folder, is not acted on until the user adopts the
folder themselves. Adoption is a decision to trust a project's `.metaensemble/`
(its check commands are run), so it is not one a folder can make for itself.

`resolve_project` is the single rule every hook and command uses to find the
adopted project. With no adopted project, callers write no project state.

The runtime gives a hook two folders. `cwd` is the working directory at the
moment the hook fires, and it moves when a shell command changes directory.
`CLAUDE_PROJECT_DIR` is the folder the session started in, and it stays put.
The working directory is consulted first, so a session that moves into another
adopted project works there; the starting folder is the fallback, so a session
that moves out to a folder nobody adopted still records where it began.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ADOPTION_FILENAME = "adoption.json"
ADOPTION_SCHEMA = 1
SUPPORTED_ADOPTION_SCHEMAS = frozenset({1})

# The user's own list of the adoptions made on this machine.
REGISTRY_FILENAME = "adopted-projects.json"
REGISTRY_SCHEMA = 1

STATE_DIR_ENV = "METAENSEMBLE_STATE_DIR"
SESSION_PROJECT_ENV = "CLAUDE_PROJECT_DIR"

# Files `adopt` wrote before 0.4.0. Their presence without an adoption record
# means the project was adopted by an earlier version and needs `migrate`.
LEGACY_ADOPTION_FILENAME = "install-decisions.yaml"


@dataclass(frozen=True)
class AdoptionRecord:
    schema: int
    adopted_at: str
    framework_version: str
    adoption_id: str


@dataclass(frozen=True)
class ProjectContext:
    """The adopted project a hook or command is acting for."""

    root: Path
    state_dir: Path
    source: str  # "environment" | "named" | "working-directory" | "session-start"

    @property
    def meta_dir(self) -> Path:
        return self.state_dir.parent

    @property
    def db_path(self) -> Path:
        return self.state_dir / "department.db"

    @property
    def hooks_log_path(self) -> Path:
        return self.meta_dir / "hooks" / "log.jsonl"


# --- The adoption record ---------------------------------------------------


def adoption_path(root: Path) -> Path:
    return Path(root) / ".metaensemble" / ADOPTION_FILENAME


def read_adoption(root: Path) -> AdoptionRecord | None:
    """Return the project's adoption record, or None when absent or invalid."""
    path = adoption_path(root)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    schema = data.get("schema")
    if isinstance(schema, bool) or schema not in SUPPORTED_ADOPTION_SCHEMAS:
        return None
    return AdoptionRecord(
        schema=int(schema),
        adopted_at=str(data.get("adopted_at") or ""),
        framework_version=str(data.get("framework_version") or ""),
        adoption_id=str(data.get("adoption_id") or ""),
    )


def registry_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".metaensemble" / REGISTRY_FILENAME


def _read_registry(home: Path | None = None) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(registry_path(home).read_text())
    except (OSError, ValueError, RuntimeError):
        return {}
    entries = data.get("adoptions") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(key): value for key, value in entries.items() if isinstance(value, dict)}


def _write_registry(entries: Mapping[str, Mapping[str, Any]], home: Path | None = None) -> None:
    path = registry_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"schema": REGISTRY_SCHEMA, "adoptions": dict(entries)}, indent=2) + "\n")
    tmp.replace(path)


def register_adoption(record: AdoptionRecord, root: Path, home: Path | None = None) -> None:
    """Note, on this machine, that the user adopted this project."""
    if not record.adoption_id:
        return
    entries = _read_registry(home)
    entries[record.adoption_id] = {
        "root": str(Path(root).resolve(strict=False)),
        "registered_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_registry(entries, home)


def unregister_adoption(adoption_id: str, home: Path | None = None) -> None:
    entries = _read_registry(home)
    if entries.pop(adoption_id, None) is not None:
        _write_registry(entries, home)


def is_registered(record: AdoptionRecord | None, home: Path | None = None) -> bool:
    """True when this adoption was made on this machine."""
    if record is None or not record.adoption_id:
        return False
    return record.adoption_id in _read_registry(home)


def is_adopted(root: Path) -> bool:
    """True when the folder has an adoption record made on this machine."""
    record = read_adoption(root)
    return record is not None and is_registered(record)


def has_unrecognized_adoption(root: Path) -> bool:
    """True when the folder carries an adoption record this machine did not make.

    A cloned repository, or a folder copied from another machine. The hooks do
    not act on it until the user runs `metaensemble adopt` there.
    """
    record = read_adoption(root)
    return record is not None and not is_registered(record)


def refuses_adoption(root: Path) -> str | None:
    """Why this folder can never be a project, or None when it can."""
    resolved = Path(root).resolve(strict=False)
    if resolved == Path(resolved.anchor):
        return "the filesystem root cannot be adopted"
    try:
        if resolved == Path.home().resolve(strict=False):
            return (
                "the home directory cannot be adopted: `~/.metaensemble` is the "
                "user-level state directory"
            )
    except (OSError, RuntimeError):
        pass
    return None


def write_adoption(root: Path, *, framework_version: str | None = None) -> AdoptionRecord:
    """Write the adoption record and note the adoption on this machine.

    Keeps an existing valid record unchanged. This is the act of adopting: a
    record that came with the folder is recognized from here on.
    """
    reason = refuses_adoption(root)
    if reason:
        raise ValueError(reason)
    existing = read_adoption(root)
    if existing is not None and existing.adoption_id:
        register_adoption(existing, root)
        return existing
    if framework_version is None:
        from metaensemble import __version__ as framework_version  # local: avoids an import cycle
    record = AdoptionRecord(
        schema=ADOPTION_SCHEMA,
        adopted_at=datetime.now(timezone.utc).isoformat(),
        framework_version=str(framework_version),
        adoption_id=str(uuid.uuid4()),
    )
    path = adoption_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(record), indent=2) + "\n")
    tmp.replace(path)
    register_adoption(record, root)
    return record


def remove_adoption(root: Path) -> bool:
    record = read_adoption(root)
    path = adoption_path(root)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    if record is not None and record.adoption_id:
        unregister_adoption(record.adoption_id)
    return True


def has_legacy_adoption(root: Path) -> bool:
    """True for a project adopted before 0.4.0: old adoption files, no record."""
    meta = Path(root) / ".metaensemble"
    return (
        read_adoption(root) is None
        and (meta / LEGACY_ADOPTION_FILENAME).is_file()
        and (meta / "state").is_dir()
    )


# --- Finding the project ---------------------------------------------------


def _main_checkout_of_worktree(start: Path) -> Path | None:
    """For a folder inside a linked git worktree, the main checkout's folder.

    A linked worktree has a `.git` *file* whose `gitdir:` line points at
    `<main>/.git/worktrees/<name>`. Read without running git.
    """
    for candidate in (start, *start.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return None  # a main checkout, not a linked worktree
        if not marker.is_file():
            continue
        try:
            first = marker.read_text().strip().splitlines()[0]
        except (OSError, IndexError):
            return None
        if not first.lower().startswith("gitdir:"):
            return None
        gitdir = Path(first.split(":", 1)[1].strip())
        if not gitdir.is_absolute():
            gitdir = (candidate / gitdir).resolve(strict=False)
        parts = gitdir.parts
        if len(parts) >= 3 and parts[-2] == "worktrees" and parts[-3] == ".git":
            return Path(*parts[:-3])
        return None
    return None


def find_adopted_root(start: Path | str | None) -> Path | None:
    """The nearest adopted project at or above `start`.

    If none is found and `start` is inside a linked git worktree, the main
    checkout is tried: `.metaensemble/` is ignored by git, so a worktree does
    not carry the adoption record of the project it belongs to.
    """
    if not start:
        return None
    try:
        cur = Path(start).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    for candidate in (cur, *cur.parents):
        if refuses_adoption(candidate):
            continue
        if is_adopted(candidate):
            return candidate
    main = _main_checkout_of_worktree(cur)
    if main is not None and not refuses_adoption(main) and is_adopted(main):
        return main
    return None


def _nearest(start: Path | str | None, test) -> Path | None:
    if not start:
        return None
    try:
        cur = Path(start).expanduser().resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    for candidate in (cur, *cur.parents):
        if refuses_adoption(candidate):
            continue
        if test(candidate):
            return candidate
    return None


def find_legacy_root(start: Path | str | None) -> Path | None:
    """The nearest folder at or above `start` adopted by a pre-0.4.0 version."""
    return _nearest(start, has_legacy_adoption)


def find_unrecognized_root(start: Path | str | None) -> Path | None:
    """The nearest folder at or above `start` whose adoption record was not
    made on this machine."""
    return _nearest(start, has_unrecognized_adoption)


def _named_project(payload: Mapping[str, Any] | None, cwd: Path) -> Path | None:
    """The project a dispatch prompt names with `[project: /abs/path]`, if adopted."""
    if not isinstance(payload, Mapping):
        return None
    tool_input = payload.get("tool_input")
    prompt = tool_input.get("prompt") if isinstance(tool_input, Mapping) else None
    if not isinstance(prompt, str) or "[project:" not in prompt:
        return None
    from metaensemble.lib.recording import parse_markers  # local: avoids an import cycle

    raw = parse_markers(prompt).get("project_path")
    if not raw:
        return None
    root = Path(raw).expanduser()
    if not root.is_absolute():
        root = cwd / root
    root = root.resolve(strict=False)
    return root if is_adopted(root) and not refuses_adoption(root) else None


def payload_cwd(payload: Mapping[str, Any] | None) -> Path:
    """The hook's working directory: the payload's `cwd`, else the process's."""
    raw = payload.get("cwd") if isinstance(payload, Mapping) else None
    if isinstance(raw, str) and raw:
        return Path(raw)
    return Path.cwd()


def resolve_project(
    payload: Mapping[str, Any] | None = None,
    *,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ProjectContext | None:
    """Find the adopted project for a hook payload or a command.

    Order of precedence:

    1. A project named in the dispatch prompt, if it is an adopted root.
    2. A state directory named in the environment (`METAENSEMBLE_STATE_DIR`),
       an operator setting for tests and custom deployments. Used as given.
    3. The nearest adopted project at or above the working directory.
    4. The nearest adopted project at or above the folder the session started
       in (`CLAUDE_PROJECT_DIR`).
    5. None. The caller writes no project state.
    """
    env = os.environ if environ is None else environ
    where = cwd if cwd is not None else payload_cwd(payload)

    named = _named_project(payload, where)
    if named is not None:
        return ProjectContext(root=named, state_dir=named / ".metaensemble" / "state", source="named")

    override = env.get(STATE_DIR_ENV)
    if override:
        return ProjectContext(root=where.resolve(strict=False), state_dir=Path(override), source="environment")

    root = find_adopted_root(where)
    if root is not None:
        return ProjectContext(root=root, state_dir=root / ".metaensemble" / "state", source="working-directory")

    root = find_adopted_root(env.get(SESSION_PROJECT_ENV))
    if root is not None:
        return ProjectContext(root=root, state_dir=root / ".metaensemble" / "state", source="session-start")

    return None


def why_not_a_project(
    start: Path | str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, Path] | None:
    """Why the hooks do not act for a folder that looks like a project.

    Returns `("unrecognized", root)` for an adoption record this machine did
    not make, `("legacy", root)` for a project adopted before 0.4.0, or None.
    """
    env = os.environ if environ is None else environ
    for kind, finder in (("unrecognized", find_unrecognized_root), ("legacy", find_legacy_root)):
        root = finder(start) or finder(env.get(SESSION_PROJECT_ENV))
        if root is not None:
            return kind, root
    return None


def inactive_project_message(kind: str, root: Path) -> str:
    """What to tell the user about such a folder, with the command to run."""
    if kind == "unrecognized":
        return (
            f"`{root}` carries an adoption record that was not made on this machine, so it is "
            "not acted on (run `metaensemble adopt` in that folder if you trust it)"
        )
    return (
        f"`{root}` was adopted by an earlier version of MetaEnsemble and has not been "
        "migrated (run `metaensemble migrate` in that folder)"
    )


def legacy_project_notice(
    payload: Mapping[str, Any] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """One line for a folder that looks like a project and is not acted on, or None."""
    found = why_not_a_project(payload_cwd(payload), environ=environ)
    if found is None:
        return None
    kind, root = found
    if kind == "unrecognized":
        return (
            f"MetaEnsemble: `{root}` carries an adoption record that was not made on this machine "
            "and is not being recorded. Run `metaensemble adopt` in that folder if you trust it."
        )
    return (
        f"MetaEnsemble: `{root}` was adopted by an earlier version and is not being "
        "recorded. Run `metaensemble migrate` in that folder to continue."
    )
