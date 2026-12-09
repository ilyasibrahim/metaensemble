"""Diagnostic checks for MetaEnsemble installs.

The doctor exists for the first-run trust property: a new user who has
followed USER-GUIDE step 1 should have a single command that confirms
the install is healthy and points at any remediation needed. Each check
is a pure inspection (it does not change state) unless the user passes
`--fix`, in which case the doctor applies the documented remediation
for the issues it can fix safely.

Checks shipped today:
  - C1: `metaensemble` is importable from any working directory. The
        macOS-specific failure is that the editable-install `.pth` file
        in the venv's site-packages has had its `UF_HIDDEN` flag set
        (a known macOS condition), which causes Python's site.py to
        skip it at startup ("Skipping hidden .pth file" in -v output).
        The fix is `chflags nohidden` on the affected files.
  - C2: Hook scripts referenced in `~/.claude/settings.json` exist on
        disk and the Python interpreter the hook command names is
        executable. A missing interpreter or stale path produces the
        silent no-op failure mode that the user describes as "nothing
        is happening."
  - C3: The Manifest, Brief, and Role JSON-Schema files load and
        produce a working Draft 2020-12 validator. A corrupted schema
        would cause every Manifest to fail validation with an
        unhelpful error.
  - C4 (project-context only): the project this folder belongs to has
        an adoption record and an initialized Ledger. A project adopted
        by an earlier version is pointed at `metaensemble migrate`.
  - C5 (project-context only): The hook error log under
        `.metaensemble/hooks/log.jsonl` is tailed; the last few
        entries are surfaced. A populated log is not itself a failure
        — it is the place a curious user should look — but recurring
        identical errors indicate a real regression.
  - C14: state folders in places that never adopted the framework, and
        projects adopted by an earlier version that are not migrated.
        Reported only; nothing is changed.
  - C15: the launcher keeps the session's folder off the import path.
  - C16: dispatch markers left by earlier versions (`--fix` removes
        the ones that no longer mean anything).
  - C17: the runtime version the recorded Runs came from, against the
        versions this release was tested on.

The project checks look at the adopted project the current folder
belongs to, so they give the same answer from a subfolder. Outside an
adopted project they look at the folder itself.

The doctor returns a non-zero exit code when at least one check is in
the `FAIL` state. `WARN` states pass with messaging. The output is
plain Markdown, suitable for direct relay to the Principal.
"""
from __future__ import annotations

import json
import os
import platform
import re
import stat
import subprocess  # nosec B404
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from metaensemble.lib.ledger import (
    OUTCOME_RECORDING_FAILED,
    read_post_task_failed_log_entries,
)


# --- Result types ---------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one check."""

    check_id: str
    title: str
    status: str  # "OK" | "WARN" | "FAIL" | "SKIP"
    detail: str
    remediation: str | None = None
    fixed: bool = False


@dataclass(frozen=True)
class DoctorReport:
    """The collected results of a doctor run."""

    results: list[CheckResult] = field(default_factory=list)

    @property
    def has_failures(self) -> bool:
        return any(r.status == "FAIL" for r in self.results)


# --- Helpers --------------------------------------------------------------


def _is_macos() -> bool:
    return platform.system() == "Darwin"


def _doctor_project() -> tuple[Path, Path, bool]:
    """What the project checks look at: (folder, state folder, adopted).

    The adopted project the current folder belongs to, so a run from a
    subfolder looks at the project and not at the subfolder. Outside an
    adopted project, the folder itself: state an earlier version left there
    can still be inspected, and C4 says that it is not adopted.
    """
    from metaensemble.lib.project import resolve_project

    cwd = Path.cwd()
    try:
        ctx = resolve_project(cwd=cwd)
    except Exception:  # nosec B110 - the doctor must not fail on a resolution error
        ctx = None
    if ctx is not None:
        return ctx.root, ctx.state_dir, True
    return cwd, cwd / ".metaensemble" / "state", False


def _venv_site_packages() -> Path | None:
    """Locate the active interpreter's site-packages directory.

    Uses `sys.prefix` (the venv root) without `.resolve()`, because the
    venv's `bin/python` is a symlink back to the system interpreter and
    resolving the symlink would point us at the wrong tree.
    """
    if sys.prefix == sys.base_prefix:
        return None  # not in a venv
    venv_root = Path(sys.prefix)
    if not (venv_root / "pyvenv.cfg").exists():
        return None
    for libdir in (venv_root / "lib").glob("python*"):
        sp = libdir / "site-packages"
        if sp.is_dir():
            return sp
    return None


def _is_uf_hidden(path: Path) -> bool:
    """Return True when the macOS UF_HIDDEN flag is set on this path.

    On non-macOS systems this returns False unconditionally — the flag
    does not exist on Linux/Windows and `stat()` does not surface it.
    """
    if not _is_macos():
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    return bool(getattr(st, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0x8000))


def _claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _read_settings() -> dict | None:
    p = _claude_settings_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return None


def _iter_hook_commands(settings: dict) -> Iterable[tuple[str, str]]:
    """Yield (event_name, full_command_string) for every wired hook.

    The agent-runtime hook spec nests: hooks -> event -> [matcher groups]
    -> hooks -> [{type, command}]. We flatten and surface each command.
    """
    hooks_root = settings.get("hooks", {}) or {}
    for event_name, groups in hooks_root.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            for hook in group.get("hooks", []) or []:
                cmd = hook.get("command")
                if isinstance(cmd, str):
                    yield event_name, cmd


def _shellsplit_first_two(cmd: str) -> tuple[str | None, str | None]:
    """Return (interpreter_path, script_path) from a hook command.

    Hook commands are 'pyinterp script.py'. They may have either argument
    quoted with single or double quotes. We use shlex to parse robustly.
    """
    import shlex

    try:
        parts = shlex.split(cmd)
    except ValueError:
        return None, None
    interp = parts[0] if parts else None
    script = parts[1] if len(parts) >= 2 else None
    return interp, script


# --- Checks ---------------------------------------------------------------


def _launcher_path() -> Path:
    """Standard location for the rendered me-run launcher."""
    return Path.home() / ".metaensemble" / "bin" / "me-run"


def check_pth_files(*, fix: bool = False) -> CheckResult:
    """C1: deprecated after wheel-based installs; kept as SKIP for ID stability.

    Older versions checked the editable-install `.pth` file for the
    macOS `UF_HIDDEN` flag that caused `ModuleNotFoundError: No module
    named 'core'`. The supported install is now `pip install
    metaensemble` (wheel), which has no `.pth` file. C9 (new) covers
    the runtime-vendoring story that replaces this.

    Returns SKIP so doctor still emits the row (preserving check-ID
    stability for any tutorial or muscle memory pointing at C1) but
    never flags a problem. The `fix` flag is accepted and ignored.
    """
    _ = fix  # accepted for API stability, no-op
    return CheckResult(
        check_id="C1",
        title="Editable-install .pth file readable",
        status="SKIP",
        detail=(
            "Deprecated. The supported install is `pip install "
            "metaensemble` (wheel), which has no .pth file. See C9 for the "
            "runtime-vendoring health check that replaces this."
        ),
    )


def _legacy_check_pth_files(*, fix: bool = False) -> CheckResult:
    """Legacy implementation, kept inert as reference.

    Will be deleted after we are confident no caller imports the
    pre-deprecation behavior. Not invoked by run_doctor.
    """
    sp = _venv_site_packages()
    if sp is None:
        return CheckResult(
            check_id="C1",
            title="Editable-install .pth file readable",
            status="WARN",
            detail="Not running inside a venv; .pth-flag check skipped.",
        )

    hidden = [p for p in sp.glob("*.pth") if _is_uf_hidden(p)]
    launcher = _launcher_path()
    launcher_present = launcher.exists() and os.access(launcher, os.X_OK)

    if not hidden:
        return CheckResult(
            check_id="C1",
            title="Editable-install .pth file readable",
            status="OK",
            detail=f"All .pth files in {sp.name}/ are readable by site.py.",
        )

    paths = ", ".join(p.name for p in hidden)

    # The durable fix: render the launcher (or note it already exists).
    launcher_remediation = (
        "Run the bootstrap script to render the durable launcher:\n"
        "  ./scripts/bootstrap.sh\n"
        "Then invoke MetaEnsemble through `~/.metaensemble/bin/me-run <subcommand>`. "
        "The launcher sets PYTHONPATH explicitly and never touches the .pth file, "
        "so the hidden flag stops mattering."
    )

    chflags_remediation = (
        "If the project lives outside iCloud-synced folders, the flag can be "
        "cleared and will stay clear:\n"
        f"  chflags nohidden {' '.join(repr(str(p)) for p in hidden)}"
    )

    remediation = launcher_remediation + "\n\n" + chflags_remediation

    if fix and _is_macos():
        try:
            subprocess.run(  # nosec
                ["chflags", "nohidden", *[str(p) for p in hidden]],
                check=True,
                capture_output=True,
            )
            # The chflags ran; whether it sticks depends on iCloud sync state.
            return CheckResult(
                check_id="C1",
                title="Editable-install .pth file readable",
                status="OK",
                detail=(
                    f"Cleared UF_HIDDEN on: {paths}. site.py will now process the file. "
                    "If the flag returns within a few seconds, the project is in an "
                    "iCloud-synced location; render the durable launcher via "
                    "`./scripts/bootstrap.sh`."
                ),
                remediation=None,
                fixed=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            return CheckResult(
                check_id="C1",
                title="Editable-install .pth file readable",
                status="FAIL",
                detail=f"Hidden .pth files found ({paths}); chflags failed: {exc}.",
                remediation=remediation,
            )

    # Launcher already present: hidden .pth no longer blocks operation.
    if launcher_present:
        return CheckResult(
            check_id="C1",
            title="Editable-install .pth file readable",
            status="WARN",
            detail=(
                f"Hidden .pth files present ({paths}), but the launcher at "
                f"{launcher} works around them. Invoke MetaEnsemble through "
                "`~/.metaensemble/bin/me-run`."
            ),
        )

    return CheckResult(
        check_id="C1",
        title="Editable-install .pth file readable",
        status="FAIL",
        detail=f"Hidden .pth files (site.py will skip): {paths}.",
        remediation=remediation,
    )


def _hook_script_name(command: str) -> str | None:
    import shlex

    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    return Path(parts[-1]).name if parts else None


def _missing_hook_registrations(commands: list[tuple[str, str]]) -> list[str]:
    """Hook registrations this version expects and settings.json lacks.

    Only reported once setup has run: with none of this framework's hooks
    registered there is nothing to compare against.
    """
    try:
        from metaensemble.lib.installer import _metaensemble_hook_entries

        expected = {
            (event, _hook_script_name(hook.get("command", "")))
            for event, entries in _metaensemble_hook_entries().items()
            for entry in entries
            for hook in entry.get("hooks", [])
        }
    except Exception:  # nosec B110 - a comparison that cannot be made is not a finding
        return []
    ours = {name for _event, name in expected if name}
    have = {(event, _hook_script_name(cmd)) for event, cmd in commands}
    if not any(name in ours for _event, name in have):
        return []
    return sorted(f"{event} → {name}" for event, name in expected - have if name)


def check_hook_wiring() -> CheckResult:
    """C2: Each hook command's interpreter and script exist on disk."""
    settings = _read_settings()
    if settings is None:
        return CheckResult(
            check_id="C2",
            title="Hook scripts wired correctly in ~/.claude/settings.json",
            status="WARN",
            detail="~/.claude/settings.json not found or unreadable.",
            remediation=(
                "Run `metaensemble user-setup --layout=namespaced` "
                "(or `--layout=top-level`) to register MetaEnsemble's hooks."
            ),
        )

    commands = list(_iter_hook_commands(settings))
    if not commands:
        return CheckResult(
            check_id="C2",
            title="Hook scripts wired correctly in ~/.claude/settings.json",
            status="WARN",
            detail="settings.json contains no hook entries.",
            remediation=(
                "Run `metaensemble user-setup` to register the SessionStart, "
                "PreToolUse, PostToolUse, and Stop hooks."
            ),
        )

    broken: list[str] = []
    for event, cmd in commands:
        import shlex
        try:
            parts = shlex.split(cmd)
        except ValueError:
            broken.append(f"{event}: command does not shell-parse: {cmd!r}")
            continue

        if not parts:
            broken.append(f"{event}: empty hook command")
            continue

        # Two valid forms (see installer._hook_command):
        #
        #   Launcher form: `<launcher> hook <script>.py`
        #     parts[0] = launcher path, parts[1] = "hook", parts[2] = script.
        #     The script is a filename relative to `metaensemble/hooks/`; resolve it.
        #
        #   Direct form:   `<interpreter> <script_abs_path>`
        #     parts[0] = interpreter, parts[1] = absolute script path.
        if (
            len(parts) >= 3
            and parts[0].endswith("/me-run")
            and parts[1] == "hook"
        ):
            launcher = Path(parts[0])
            if not launcher.exists():
                broken.append(f"{event}: launcher `{launcher}` not found")
                continue
            from metaensemble.cli import CORE_DIR
            script_path = CORE_DIR / "hooks" / parts[2]
            if not script_path.exists():
                broken.append(f"{event}: launcher script `{parts[2]}` not in metaensemble/hooks/")
            continue

        interp = parts[0]
        script = parts[1] if len(parts) >= 2 else None
        if interp and not Path(interp).exists():
            broken.append(f"{event}: interpreter `{interp}` not found")
        if script and not Path(script).exists():
            broken.append(f"{event}: script `{script}` not found")

    if not broken:
        missing = _missing_hook_registrations(commands)
        if missing:
            return CheckResult(
                check_id="C2",
                title="Hook scripts wired correctly in ~/.claude/settings.json",
                status="WARN",
                detail=(
                    f"All {len(commands)} hook command(s) point at existing interpreter and script, "
                    f"but this version registers {len(missing)} more that settings.json does not have: "
                    + ", ".join(missing)
                    + ". Until they are registered, a Run whose end is not seen at a turn end stays "
                    "pending, and a standing Executor is not handed its history."
                ),
                remediation="Run `metaensemble user-setup` again. It adds the missing registrations and keeps yours.",
            )
        return CheckResult(
            check_id="C2",
            title="Hook scripts wired correctly in ~/.claude/settings.json",
            status="OK",
            detail=f"All {len(commands)} hook command(s) point at existing interpreter and script.",
        )

    return CheckResult(
        check_id="C2",
        title="Hook scripts wired correctly in ~/.claude/settings.json",
        status="FAIL",
        detail="; ".join(broken),
        remediation=(
            "Re-run `metaensemble user-setup` to rewrite settings.json with the current "
            "interpreter and script paths, or edit ~/.claude/settings.json by hand."
        ),
    )


def check_schemas() -> CheckResult:
    """C3: The shipped JSON schemas load and compile."""
    try:
        from metaensemble.lib.manifest import _validator

        for name in ("manifest.schema.json", "brief.schema.json", "role.schema.json"):
            _validator(name)
    except Exception as exc:
        return CheckResult(
            check_id="C3",
            title="JSON schemas load and validate",
            status="FAIL",
            detail=f"{type(exc).__name__}: {exc}",
            remediation=(
                "metaensemble/schemas/*.json is corrupted or unreadable. Restore from "
                "version control or reinstall MetaEnsemble."
            ),
        )

    return CheckResult(
        check_id="C3",
        title="JSON schemas load and validate",
        status="OK",
        detail="manifest, brief, and role schemas all compile cleanly.",
    )


def check_project_state() -> CheckResult:
    """C4: The project this folder belongs to is adopted and has a Ledger."""
    root, state_dir, adopted = _doctor_project()
    if not state_dir.exists():
        return CheckResult(
            check_id="C4",
            title="Project state directory initialized",
            status="WARN",
            detail=f"{state_dir} does not exist in this cwd.",
            remediation=(
                "If this project should use MetaEnsemble, run `metaensemble adopt` "
                "from the project root. Use `metaensemble init` only when you want "
                "project state without full adoption. If you ran the doctor from "
                "outside a project, this warning is expected."
            ),
        )

    db = state_dir / "department.db"
    if not db.exists():
        return CheckResult(
            check_id="C4",
            title="Project state directory initialized",
            status="FAIL",
            detail=f"{state_dir} exists but {db.name} is missing.",
            remediation="Run `metaensemble init --force` to rebuild the Ledger schema.",
        )

    # Confirm the schema is initialized by reading the four expected tables.
    try:
        import sqlite3
        # Open read-only so doctor can inspect a project Ledger without
        # needing to create SQLite journal/WAL side files. Under restricted
        # filesystem sandboxes a valid DB can otherwise surface as
        # "unable to open database file", which is a permissions problem,
        # not corruption.
        uri = f"{db.resolve(strict=False).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        conn.close()
    except sqlite3.DatabaseError as exc:
        message = str(exc)
        if "unable to open database file" in message.lower():
            home = Path.home()
            cwd = Path.cwd()
            in_icloud_default = sys.platform == "darwin" and any(
                cwd.is_relative_to(home / sub) for sub in ("Desktop", "Documents")
            )
            remediation = (
                "Re-run `metaensemble doctor` with normal project filesystem "
                "permissions. If it still fails, inspect the DB with "
                "`sqlite3 <path> '.schema runs'`."
            )
            if in_icloud_default:
                remediation += (
                    " This project sits under ~/Desktop or ~/Documents, which "
                    "are iCloud-synced by default on macOS. Intermittent "
                    '"unable to open database file" errors can occur when '
                    "iCloud has placed state files in a dataless placeholder "
                    "state. Either host active MetaEnsemble projects outside "
                    "iCloud-synced paths, or exclude this project in System "
                    "Settings → iCloud → Drive → Desktop & Documents Folders. "
                    "See docs/USER-GUIDE.md (When something feels off) for the "
                    "full recipe."
                )
            return CheckResult(
                check_id="C4",
                title="Project state directory initialized",
                status="WARN",
                detail=(
                    f"Ledger DB at {db} exists but could not be opened "
                    f"read-only: {exc}. This is usually a filesystem "
                    "permission or sandbox restriction, not database corruption."
                ),
                remediation=remediation,
            )
        return CheckResult(
            check_id="C4",
            title="Project state directory initialized",
            status="FAIL",
            detail=f"Ledger DB at {db} is unreadable or corrupted: {exc}",
            remediation="Move the corrupted DB aside and run `metaensemble init --force`.",
        )

    expected = {"roles", "executors", "tasks", "runs"}
    missing = expected - tables
    if missing:
        return CheckResult(
            check_id="C4",
            title="Project state directory initialized",
            status="FAIL",
            detail=f"Ledger DB missing tables: {sorted(missing)}",
            remediation="Run `metaensemble init --force` to apply migrations.",
        )

    if not adopted:
        from metaensemble.lib.project import (
            has_legacy_adoption,
            has_unrecognized_adoption,
            unrecognized_adoption_reason,
        )

        if has_unrecognized_adoption(root):
            return CheckResult(
                check_id="C4",
                title="Project state directory initialized",
                status="WARN",
                detail=f"{root} {unrecognized_adoption_reason(root)}. The hooks do not act here.",
                remediation=(
                    "If you trust this folder, run `metaensemble adopt` here. Adopting means its "
                    "`.metaensemble/` is trusted, including any check commands in `quality.yaml`, "
                    "so read that file first."
                ),
            )
        if has_legacy_adoption(root):
            return CheckResult(
                check_id="C4",
                title="Project state directory initialized",
                status="WARN",
                detail=(
                    f"{root} was adopted by an earlier version and has no adoption record. "
                    "This version's hooks record nothing here until the project is migrated."
                ),
                remediation=(
                    "Run `metaensemble migrate --dry-run` from the project root to see what a "
                    "migration does, then `metaensemble migrate`. It snapshots the Ledger first "
                    "and can be undone with `metaensemble migrate --rollback`."
                ),
            )
        return CheckResult(
            check_id="C4",
            title="Project state directory initialized",
            status="WARN",
            detail=(
                f"{state_dir} is there, but {root} has no adoption record, so the hooks do not "
                "act in this folder."
            ),
            remediation=(
                "If this folder should be a project, run `metaensemble adopt` here. If it should "
                "not, the state folder is a leftover; C14 lists it."
            ),
        )

    detail = f"{state_dir} present with all four Ledger tables."
    try:
        from metaensemble.lib.migration import read_ledger_facts
        from metaensemble.lib.project import read_adoption

        record = read_adoption(root)
        if record is not None:
            detail += f" Adopted {record.adopted_at[:10]} with version {record.framework_version}."
        gaps = read_ledger_facts(db).schema_gaps
        if gaps:
            detail += (
                f" {len(gaps)} table change(s) from a newer version are applied the next time the "
                "Ledger is opened."
            )
    except Exception:  # nosec B110 - extra detail only
        pass
    return CheckResult(
        check_id="C4",
        title="Project state directory initialized",
        status="OK",
        detail=detail,
    )


def check_hook_log(
    *,
    tail: int = 5,
    recent_days: int = 7,
    recent_warn_threshold: int = 3,
    now: datetime | None = None,
) -> CheckResult:
    """C5: Tail the hook error log to surface recurring silent failures.

    The log is append-only and never rotated, so the verdict keys on
    RECENT recurrence — `recent_warn_threshold` or more entries inside
    the `recent_days` window — rather than lifetime volume. A log that
    accumulated noise months ago (e.g. from a since-fixed leak) must not
    warn forever; a burst this week must.
    """
    log_path = _doctor_project()[1].parent / "hooks" / "log.jsonl"
    if not log_path.exists():
        return CheckResult(
            check_id="C5",
            title="Hook error log healthy",
            status="OK",
            detail="No hook errors recorded.",
        )

    try:
        lines = log_path.read_text().splitlines()
    except OSError as exc:
        return CheckResult(
            check_id="C5",
            title="Hook error log healthy",
            status="WARN",
            detail=f"Could not read {log_path}: {exc}",
        )

    if not lines:
        return CheckResult(
            check_id="C5",
            title="Hook error log healthy",
            status="OK",
            detail="Hook error log is empty.",
        )

    all_parsed: list[dict] = []
    for line in lines:
        try:
            all_parsed.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not all_parsed:
        return CheckResult(
            check_id="C5",
            title="Hook error log healthy",
            status="WARN",
            detail=f"{len(lines)} log line(s) present but none parsed as JSON.",
        )

    reference = now or datetime.now(timezone.utc)
    cutoff = reference - timedelta(days=recent_days)
    recent_entries: list[dict] = []
    for entry in all_parsed:
        try:
            ts = datetime.fromisoformat(str(entry.get("ts", "")))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            # Unparseable timestamps count as recent: fail toward attention.
            recent_entries.append(entry)
            continue
        if ts >= cutoff:
            recent_entries.append(entry)

    status = "WARN" if len(recent_entries) >= recent_warn_threshold else "OK"
    shown = (recent_entries or all_parsed)[-tail:]
    summary = "; ".join(f"{e.get('ts','?')}: {e.get('kind','?')}" for e in shown)
    return CheckResult(
        check_id="C5",
        title="Hook error log healthy",
        status=status,
        detail=(
            f"{len(recent_entries)} entr(y/ies) in the last {recent_days} day(s), "
            f"{len(lines)} lifetime. Last {len(shown)} — {summary}"
        ),
        remediation=(
            "Read .metaensemble/hooks/log.jsonl. Recurring identical errors point at "
            "a real regression. Fresh-Manifest validation failures are the most common "
            "early-install cause."
        ) if status == "WARN" else None,
    )


# --- Public API -----------------------------------------------------------


def check_venv_entry_point() -> CheckResult:
    """C6: deprecated after wheel-based installs; kept as SKIP for ID stability.

    Older versions checked whether the venv's `metaensemble` script
    was the resilient launcher (rendered by bootstrap.sh) versus the
    auto-generated stub from `pip install -e .` — relevant when the
    editable-install `.pth` file was hidden by iCloud sync. The supported
    install is now `pip install metaensemble` (wheel); the
    bootstrap script and the resilient launcher template are gone.
    """
    return CheckResult(
        check_id="C6",
        title="Venv entry-point script is resilient",
        status="SKIP",
        detail=(
            "Deprecated. The supported install is `pip install "
            "metaensemble` (wheel); the bootstrap-rendered launcher this check "
            "looked for no longer exists. See C9 for the runtime-vendoring "
            "health check that replaces this."
        ),
    )


def _legacy_check_venv_entry_point() -> CheckResult:
    """Legacy implementation, kept inert as reference. Not called."""
    sp = _venv_site_packages()
    if sp is None:
        return CheckResult(
            check_id="C6",
            title="Venv entry-point script is resilient",
            status="WARN",
            detail="Not running inside a venv; entry-point check skipped.",
        )

    venv_root = Path(sys.prefix)
    script = venv_root / "bin" / "metaensemble"
    if not script.exists():
        return CheckResult(
            check_id="C6",
            title="Venv entry-point script is resilient",
            status="WARN",
            detail=f"Entry-point script {script} is missing.",
            remediation="Run `./scripts/bootstrap.sh` from the repo root to render it.",
        )

    try:
        body = script.read_text(errors="replace")
    except OSError as exc:
        return CheckResult(
            check_id="C6",
            title="Venv entry-point script is resilient",
            status="WARN",
            detail=f"Could not read {script}: {exc}",
        )

    # The resilient launcher exports PYTHONPATH; the auto-generated stub does
    # `from metaensemble.cli import main`.
    if "PYTHONPATH" in body and "metaensemble.cli" in body:
        return CheckResult(
            check_id="C6",
            title="Venv entry-point script is resilient",
            status="OK",
            detail=f"{script} is the resilient launcher.",
        )

    return CheckResult(
        check_id="C6",
        title="Venv entry-point script is resilient",
        status="WARN",
        detail=(
            f"{script} is the auto-generated stub. It will fail when the editable "
            "install's .pth file is hidden — common under iCloud-synced folders."
        ),
        remediation=(
            "Run `./scripts/bootstrap.sh` from the repo root. The script will rewrite "
            "the entry point to use PYTHONPATH directly, bypassing the .pth file. "
            "Re-run after any `pip install` that regenerates the entry point."
        ),
    )


def check_window_capacity_calibrated() -> CheckResult:
    """C7: Is the runtime's rate-limit feed wired up?

    The cost gate's window-headroom axis is most accurate when it reads
    the runtime's own `rate_limits` field — exposed to statusline
    scripts in Claude Code v2.1.80+. `metaensemble/statusline/me_status.py`
    captures the feed and persists it for hooks and tools to read.
    This check surfaces whether the wiring is active and the data
    fresh.
    """
    try:
        from metaensemble.lib.config import effective_capacity_tokens, load_budget_config
        from metaensemble.lib.native_state import load_native_rate_limits

        config = load_budget_config()
        native = load_native_rate_limits()

        if native is None:
            return CheckResult(
                check_id="C7",
                title="Runtime rate-limit feed",
                status="WARN",
                detail=(
                    "No native rate-limit data captured. Capacity falls "
                    f"back to the manual setting ({config.window_capacity_tokens:,})."
                ),
                remediation=(
                    "Register MetaEnsemble's statusline script: run "
                    "`metaensemble user-setup` (or re-run it) — the installer "
                    "wires the statusline. The first Claude Code session "
                    "that runs with the statusline will populate the data."
                ),
            )

        if not native.is_fresh:
            age_min = (native.age_seconds or 0) / 60.0
            return CheckResult(
                check_id="C7",
                title="Runtime rate-limit feed",
                status="WARN",
                detail=(
                    f"Last rate-limit capture is {age_min:.0f} min old "
                    "(considered stale beyond 5 min). The cost gate falls "
                    "back to the manual capacity until a session refreshes "
                    "the statusline."
                ),
            )

        if native.five_hour is None:
            return CheckResult(
                check_id="C7",
                title="Runtime rate-limit feed",
                status="WARN",
                detail=(
                    "Native data present but `five_hour_window` is missing. "
                    "The runtime version may not yet ship this field; "
                    "Claude Code v2.1.80+ is required."
                ),
            )

        five_h = native.five_hour
        capacity = effective_capacity_tokens(config)
        source = (
            "manual fallback"
            if capacity == config.window_capacity_tokens
            else "native used_percentage + observed burn for current cwd"
        )
        seven_d_str = (
            f", 7-day {native.seven_day.used_percentage:.1f}%"
            if native.seven_day is not None else ""
        )
        return CheckResult(
            check_id="C7",
            title="Runtime rate-limit feed",
            status="OK",
            detail=(
                f"Capacity: {capacity:,} tokens (source: {source}; "
                f"cwd: {Path.cwd()}). "
                f"5-hour window: {five_h.used_percentage:.1f}% used"
                f"{seven_d_str}. Resets at {five_h.resets_at}."
            ),
        )
    except Exception as exc:
        return CheckResult(
            check_id="C7",
            title="Runtime rate-limit feed",
            status="WARN",
            detail=f"Could not read native rate-limit state: {exc}",
        )


def check_command_namespacing() -> CheckResult:
    """C8: Detect cross-project duplicate slash-command installation.

    A user who runs `metaensemble user-setup --layout=namespaced`
    and `--layout=top-level` later can end up with both forms of the
    seven slash commands wired at the user runtime: the namespaced
    `~/.claude/commands/metaensemble/dispatch.md` from namespaced layout and
    the top-level `~/.claude/commands/dispatch.md` from top-level layout.
    Both work; the runtime exposes both as live commands. The redundancy
    is functional but easy to misread as a misconfiguration, and it
    inflates the runtime's command palette.

    This check surfaces the state and points at the resolution paths
    (uninstall the unwanted layout or accept the duplication and ignore
    one form).
    """
    commands_dir = Path.home() / ".claude" / "commands"
    namespaced_dir = commands_dir / "metaensemble"
    has_namespaced = namespaced_dir.is_dir()

    canonical_top_level = (
        "dispatch", "executors", "ledger", "perf",
        "relaunch", "standup", "limits",
    )
    duplicated_top_level = [
        name for name in canonical_top_level
        if (commands_dir / f"{name}.md").exists()
    ]

    styles_dir = Path.home() / ".claude" / "output-styles"
    duplicated_styles: list[str] = []
    for name in ("wire", "deliverable"):
        if (styles_dir / f"{name}.md").exists() and (
            styles_dir / f"metaensemble-{name}.md"
        ).exists():
            duplicated_styles.append(name)

    if has_namespaced and duplicated_top_level:
        labels = []
        labels.append(
            f"top-level commands also present ({len(duplicated_top_level)}): "
            + ", ".join(duplicated_top_level)
        )
        if duplicated_styles:
            labels.append(
                "duplicated output styles: "
                + ", ".join(f"{s} + metaensemble-{s}" for s in duplicated_styles)
            )
        return CheckResult(
            check_id="C8",
            title="Slash-command namespacing",
            status="WARN",
            detail=(
                "Both namespaced and top-level slash commands are installed at "
                "the user runtime. " + "; ".join(labels) + "."
            ),
            remediation=(
                "If this is intentional (you want both `/dispatch` and "
                "`/metaensemble:dispatch` available), no action is needed. "
                "Otherwise: run `metaensemble user-teardown`, then re-run "
                "`metaensemble user-setup --layout={namespaced,top-level}` "
                "to install the layout you want to keep."
            ),
        )

    return CheckResult(
        check_id="C8",
        title="Slash-command namespacing",
        status="OK",
        detail=(
            "No duplicate namespacing detected — only one of "
            "{namespaced, top-level} is installed at the user runtime."
        ),
    )


def check_runtime_vendored() -> CheckResult:
    """C9: runtime vendoring health.

    Verifies the user-level runtime that backs every slash command, the
    skill, output styles, and the runner:

      - `~/.metaensemble/runtime` exists AND is a symlink (not a regular
        directory from a legacy install).
      - Resolves to a versioned dir under `~/.metaensemble/runtime-versions/`.
      - That version dir has a MANIFEST that verifies (every listed file
        present, hashes match, required files present).
      - The runner at `runtime/bin/me-run` is executable.
    """
    from metaensemble.lib.installer import (
        _runtime_root, _runtime_versions_dir, _runner_path,
        _verify_runtime_manifest_safe,
    )

    runtime = _runtime_root()
    if not runtime.exists() and not runtime.is_symlink():
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="WARN",
            detail=f"{runtime} does not exist.",
            remediation="Run `metaensemble user-setup` to vendor the runtime.",
        )
    if not runtime.is_symlink():
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="FAIL",
            detail=(
                f"{runtime} exists but is not a symlink. The "
                "runtime must be a symlink into runtime-versions/ for the "
                "atomic-swap guarantee to hold."
            ),
            remediation=(
                "Run `metaensemble user-teardown --purge-state` then "
                "`metaensemble user-setup` to re-vendor cleanly."
            ),
        )

    try:
        target = runtime.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="FAIL",
            detail=f"{runtime} symlink does not resolve: {exc}",
            remediation="Run `metaensemble user-setup` to re-vendor.",
        )

    versions_dir = _runtime_versions_dir()
    try:
        target.relative_to(versions_dir)
    except ValueError:
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="WARN",
            detail=(
                f"{runtime} -> {target}: target is outside "
                f"{versions_dir}. This may be intentional (manual override) "
                "but bypasses the GC + recovery contract."
            ),
        )

    if not _verify_runtime_manifest_safe(target):
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="FAIL",
            detail=f"{target}/MANIFEST is missing or fails verification.",
            remediation="Run `metaensemble user-setup` to re-vendor.",
        )

    runner = _runner_path()
    if not runner.exists() or not os.access(runner, os.X_OK):
        return CheckResult(
            check_id="C9",
            title="Runtime vendored",
            status="FAIL",
            detail=f"Runner {runner} is missing or not executable.",
            remediation="Run `metaensemble user-setup` to re-vendor.",
        )

    return CheckResult(
        check_id="C9",
        title="Runtime vendored",
        status="OK",
        detail=(
            f"Runtime at {target.name}; MANIFEST verified; runner executable."
        ),
    )


def _parse_doctor_ts(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_run_rows(db_path: Path, run_ids: set[str]) -> dict[str, tuple[str, str | None]]:
    if not run_ids:
        return {}
    import sqlite3

    placeholders = ",".join("?" for _ in sorted(run_ids))
    uri = f"{db_path.resolve(strict=False).as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            # The interpolated fragment is only generated `?` placeholders;
            # every value is parameterized. Not an injection surface.
            f"SELECT run_id, outcome, failure_reason FROM runs WHERE run_id IN ({placeholders})",  # nosec B608
            tuple(sorted(run_ids)),
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]): (str(row[1]), row[2]) for row in rows}


def _recent_unobserved_rows(db_path: Path, since: datetime) -> list[str]:
    """Recent Runs that were closed without anything showing how they ended.

    A Run recorded as interrupted because its session was seen to end is not
    one of these: that end was observed.
    """
    import sqlite3

    uri = f"{db_path.resolve(strict=False).as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        legacy = (
            "(outcome IN ('interrupted', 'budget_exceeded') "
            "OR failure_reason LIKE '%before PostToolUse%' "
            "OR failure_reason LIKE '%stale sidecar%')"
        )
        if "end_evidence" in columns:
            where = (
                "(end_evidence IN ('not_listed', 'turn_ended', 'horizon') "
                f"OR (end_evidence IS NULL AND {legacy}))"
            )
        else:
            where = legacy
        rows = conn.execute(
            # `where` is one of two fixed fragments built above. Not an injection surface.
            f"SELECT run_id, outcome, failure_reason FROM runs WHERE ended_ts >= ? AND {where} "  # nosec B608
            "ORDER BY ended_ts DESC LIMIT 10",
            (since.isoformat(),),
        ).fetchall()
    finally:
        conn.close()
    return [
        f"{row[0]} ({row[1]}: {row[2] or 'no failure_reason'})"
        for row in rows
    ]


def check_ledger_recording_health() -> CheckResult:
    """C10: surface failed Run recording rather than burying it in hook logs."""
    cwd = Path.cwd()
    state_path = _doctor_project()[1]
    log_path = state_path.parent / "hooks" / "log.jsonl"
    db = state_path / "department.db"
    source = f"cwd={cwd}; state={state_path}; log={log_path}"

    if not state_path.exists():
        return CheckResult(
            check_id="C10",
            title="Ledger recording health",
            status="SKIP",
            detail=f"No project state directory to inspect ({source}).",
        )
    if not db.exists():
        return CheckResult(
            check_id="C10",
            title="Ledger recording health",
            status="SKIP",
            detail=f"No Ledger DB to inspect yet ({source}).",
        )

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    try:
        failures = read_post_task_failed_log_entries(log_path, since=since)
        run_ids = {entry.run_id for entry in failures if entry.run_id}
        runs = _read_run_rows(db, run_ids)
        unobserved = _recent_unobserved_rows(db, since)
    except Exception as exc:
        return CheckResult(
            check_id="C10",
            title="Ledger recording health",
            status="WARN",
            detail=f"Could not inspect Ledger recording health: {exc} ({source}).",
        )

    unmatched = []
    matched_recording_failed = 0
    for entry in failures:
        row = runs.get(entry.run_id or "")
        if row is not None and row[0] == OUTCOME_RECORDING_FAILED:
            matched_recording_failed += 1
            continue
        unmatched.append(entry)

    if unmatched:
        sample = "; ".join(
            f"{entry.run_id or '<missing-run-id>'}: {entry.message or 'no message'}"
            for entry in unmatched[:3]
        )
        return CheckResult(
            check_id="C10",
            title="Ledger recording health",
            status="FAIL",
            detail=(
                f"{len(unmatched)} recent post-task-failed hook-log entr"
                f"{'y' if len(unmatched) == 1 else 'ies'} have no matching "
                f"`{OUTCOME_RECORDING_FAILED}` Run row. {sample}. {source}."
            ),
            remediation=(
                "Run `metaensemble reconcile` from the project root. If the "
                "same run remains unmatched, inspect the hook-log message and "
                "the pending sidecar for that run_id."
            ),
        )

    warnings: list[str] = []
    if unobserved:
        warnings.append(
            f"{len(unobserved)} Run(s) in the last 24 hours were closed with nothing showing "
            "how they ended: " + "; ".join(unobserved[:3])
        )
    if warnings:
        return CheckResult(
            check_id="C10",
            title="Ledger recording health",
            status="WARN",
            detail=(
                "; ".join(warnings)
                + f". Matched recording_failed log pairs: {matched_recording_failed}. "
                + source
            ),
        )

    return CheckResult(
        check_id="C10",
        title="Ledger recording health",
        status="OK",
        detail=(
            "No unmatched recent post-task recording failures, and no recent Run "
            "closed without evidence of how it ended. Matched recording_failed log "
            f"pairs: {matched_recording_failed}. {source}."
        ),
    )


# C11: catalog hygiene -- detect macOS Finder / iCloud sync duplicate files
# in the catalog directories that MetaEnsemble enumerates.

_CATALOG_DUPLICATE_PATTERN = re.compile(r"^.+ \d+$")


def _catalog_scan_dirs(home: Path | None = None) -> list[Path]:
    """Catalog directories to scan for duplicate-file leakage.

    Three layers:
      - Source tree   : metaensemble/{roles,commands,skills,output-styles}
      - Vendored runtime: ~/.metaensemble/runtime/{roles,commands,skills,output-styles}
      - User-level     : ~/.claude/{commands,skills,output-styles}

    The user-level layer has no `agents/` (agents are user-authored, not a
    MetaEnsemble catalog), so it is intentionally omitted.
    """
    from metaensemble.lib import installer  # local import to avoid cycle

    home = home or Path.home()
    dirs: list[Path] = []
    catalog_subdirs = ("roles", "commands", "skills", "output-styles")

    source_root = installer.CORE_DIR
    for sub in catalog_subdirs:
        dirs.append(source_root / sub)

    runtime_root = home / ".metaensemble" / "runtime"
    for sub in catalog_subdirs:
        dirs.append(runtime_root / sub)

    user_runtime = home / ".claude"
    for sub in ("commands", "skills", "output-styles"):
        dirs.append(user_runtime / sub)

    return dirs


def _scan_catalog_for_duplicates(directory: Path) -> list[Path]:
    """Return paths in `directory` whose stem matches the duplicate pattern."""
    if not directory.is_dir():
        return []
    hits: list[Path] = []
    try:
        for entry in directory.iterdir():
            stem = entry.stem if entry.is_file() else entry.name
            if _CATALOG_DUPLICATE_PATTERN.match(stem):
                hits.append(entry)
    except OSError:
        return []
    return hits


def check_catalog_hygiene(home: Path | None = None) -> CheckResult:
    """C11: detect filesystem duplicates (`architect 2.md`, etc.) in catalogs.

    macOS Finder, iCloud Drive sync, and some pip-install upgrade paths
    leave behind " N"-suffixed conflict copies. MetaEnsemble filters them
    correctly at catalog enumeration time (`_is_canonical_curated_name`),
    so they do not poison the inspect report or the install plan. This
    check still surfaces them as a WARN so the Principal can clean them
    up: they consume iCloud quota, slow installs, and risk confusing
    third-party tooling that does not know to filter them.
    """
    all_hits: list[Path] = []
    for scan_dir in _catalog_scan_dirs(home):
        all_hits.extend(_scan_catalog_for_duplicates(scan_dir))

    if not all_hits:
        return CheckResult(
            check_id="C11",
            title="Catalog hygiene (no duplicate files in MetaEnsemble catalogs)",
            status="OK",
            detail="Zero duplicate files detected across source tree, vendored runtime, and user-level catalogs.",
        )

    # Sort for deterministic output; truncate examples to first 5.
    all_hits.sort()
    examples = "\n".join(f"  - {p}" for p in all_hits[:5])
    if len(all_hits) > 5:
        examples += f"\n  - ... ({len(all_hits) - 5} more)"

    detail = (
        f"Detected {len(all_hits)} duplicate file(s) matching the macOS Finder / "
        f"iCloud sync pattern (stem ends with ` N`). First examples:\n{examples}"
    )
    remediation = (
        "Catalog hygiene: detected duplicate files matching the macOS Finder / "
        "iCloud sync pattern (e.g., `architect 2.md`). MetaEnsemble filters these "
        "correctly at catalog enumeration time. Likely cause: iCloud Desktop & "
        "Documents sync of the project's parent directory creating conflict copies "
        "during pip install operations.\n\n"
        "To eliminate the source: exclude `.venv/` from iCloud Drive sync, OR move "
        "the project outside `~/Desktop/`. The files are safe to delete manually "
        "if you don't want them."
    )
    return CheckResult(
        check_id="C11",
        title="Catalog hygiene (no duplicate files in MetaEnsemble catalogs)",
        status="WARN",
        detail=detail,
        remediation=remediation,
    )


def check_install_topology() -> CheckResult:
    """C12: The Python pinned in `me-run` has a non-editable install of
    `metaensemble`.

    The documented install promise is that once `metaensemble user-setup`
    has vendored the runtime, the dev source tree is dispensable. That
    holds only when the pinned Python's `metaensemble` distribution was
    installed from a wheel. An editable install (`pip install -e .`)
    leaves the runner load-bearing on the source tree; deleting or
    moving the source breaks every hook.

    Returns:
      - OK when the pinned interpreter has a non-editable install.
      - WARN when the install is editable. Names the source path and
        the wheel-rebuild recovery path so the user can re-create the
        install in the documented topology.
      - FAIL when the pinned interpreter has no `metaensemble` install
        at all. Hooks and the runner would fail with `ModuleNotFoundError`.
      - WARN when the runner is missing or unparseable (user-setup has
        not been run yet, or the template shape changed).
    """
    from metaensemble.lib.topology import (
        detect_editable_install,
        runner_python_path,
    )

    pinned = runner_python_path()
    if pinned is None:
        return CheckResult(
            check_id="C12",
            title="Install topology — pinned interpreter is non-editable",
            status="WARN",
            detail=(
                "Could not locate or parse `~/.metaensemble/runtime/bin/me-run`. "
                "user-setup has not run yet, or the runner template no longer "
                "matches the generated shape."
            ),
            remediation=(
                "Run `metaensemble user-setup --layout={namespaced|top-level}` "
                "from the Python interpreter you want pinned."
            ),
        )

    topology = detect_editable_install(pinned)

    if not topology.installed:
        return CheckResult(
            check_id="C12",
            title="Install topology — pinned interpreter is non-editable",
            status="FAIL",
            detail=(
                f"Pinned Python `{pinned}` does not have `metaensemble` "
                "installed. Hooks and the runner will fail with "
                "ModuleNotFoundError on every invocation."
            ),
            remediation=(
                f"Install metaensemble into that interpreter and re-run user-setup:\n"
                f"  {pinned} -m pip install metaensemble\n"
                f"  {pinned} -m metaensemble user-setup --layout={{namespaced|top-level}}"
            ),
        )

    if topology.editable:
        return CheckResult(
            check_id="C12",
            title="Install topology — pinned interpreter is non-editable",
            status="WARN",
            detail=(
                f"Pinned Python `{pinned}` has `metaensemble` installed in "
                f"editable mode (source: {topology.source}). The runner is "
                "load-bearing on that source tree — deleting or moving it "
                "breaks every hook."
            ),
            remediation=(
                "Build a wheel and install it into a non-editable interpreter, "
                "then re-run user-setup from that interpreter:\n"
                "  python -m build --wheel\n"
                "  <other-python> -m pip install dist/metaensemble-*.whl\n"
                "  <other-python> -m metaensemble user-setup --layout=<layout>"
            ),
        )

    return CheckResult(
        check_id="C12",
        title="Install topology — pinned interpreter is non-editable",
        status="OK",
        detail=(
            f"Pinned Python `{pinned}` has a non-editable install of metaensemble. "
            "The runner is independent of any dev source tree."
        ),
    )


def _format_bounded_run_ids(ids: list[str], limit: int = 5) -> str:
    """Render at most `limit` ids so one bad directory cannot flood the report."""
    shown = ", ".join(ids[:limit])
    if len(ids) > limit:
        shown += f", ... ({len(ids) - limit} more)"
    return shown


def check_pending_sidecar_hygiene(
    *,
    stale_after: timedelta = timedelta(hours=24),
    now: datetime | None = None,
) -> CheckResult:
    """C13: surface quarantined and long-pending sidecars.

    A pending record the Ledger refuses is moved to
    `<state>/pending/quarantine/` and the move is logged once
    (`pending-run-quarantined`); after that, nothing tells the Principal
    the file exists. A record that has been pending for longer than
    `stale_after` is a different signal. A Run stays pending until there is
    evidence of how it ended, and its record is closed as `unknown` at the
    first session start after the horizon (seven days by default, a retention
    setting and not a sign that the Run ended), so a day-old record is not wrong.
    It is worth a look: the session it belonged to may have died without
    being seen to end. Age is the record's `started_ts`, file mtime as
    fallback. Records that do not parse as JSON count toward the WARN
    instead of raising: nothing can settle them, so only a human can remove
    them.
    """
    state_dir = _doctor_project()[1]
    pending_path = state_dir / "pending"
    quarantine_path = pending_path / "quarantine"
    stale_hours = stale_after.total_seconds() / 3600

    try:
        quarantined = sorted(
            entry.stem for entry in quarantine_path.glob("*.json")
        )

        reference = now or datetime.now(timezone.utc)
        cutoff = reference - stale_after
        stale: list[str] = []
        unreadable: list[str] = []
        for entry in sorted(pending_path.glob("*.json")):
            try:
                payload = json.loads(entry.read_text())
            except (OSError, json.JSONDecodeError):
                unreadable.append(entry.name)
                continue
            ts: datetime | None = None
            if isinstance(payload, dict):
                ts = _parse_doctor_ts(payload.get("started_ts"))
            if ts is None:
                try:
                    ts = datetime.fromtimestamp(
                        entry.stat().st_mtime, tz=timezone.utc
                    )
                except OSError:
                    unreadable.append(entry.name)
                    continue
            if ts <= cutoff:
                stale.append(entry.stem)
    except Exception as exc:
        return CheckResult(
            check_id="C13",
            title="Pending sidecar hygiene",
            status="WARN",
            detail=f"Could not inspect pending sidecars: {exc} ({pending_path}).",
        )

    problems: list[str] = []
    if quarantined:
        problems.append(
            f"{len(quarantined)} quarantined sidecar(s) in {quarantine_path}: "
            + _format_bounded_run_ids(quarantined)
        )
    if stale:
        problems.append(
            f"{len(stale)} pending sidecar(s) older than {stale_hours:g}h: "
            + _format_bounded_run_ids(stale)
        )
    if unreadable:
        problems.append(
            f"{len(unreadable)} pending sidecar(s) that fail to parse as JSON: "
            + _format_bounded_run_ids(unreadable)
        )

    if not problems:
        return CheckResult(
            check_id="C13",
            title="Pending sidecar hygiene",
            status="OK",
            detail=(
                "No quarantined sidecars and no pending sidecars older than "
                f"{stale_hours:g}h ({pending_path})."
            ),
        )

    remediation_parts: list[str] = []
    if quarantined:
        remediation_parts.append(
            "Inspect each quarantined sidecar (the matching "
            "`pending-run-quarantined` entry in "
            ".metaensemble/hooks/log.jsonl records why it was moved). Delete "
            "it when it is test residue or unrecoverable; otherwise fix the "
            "cause, move the file back into pending/, and run "
            "`metaensemble reconcile`."
        )
    if stale:
        remediation_parts.append(
            "A Run stays pending until its end is confirmed. Its record is closed "
            "as `unknown` at the first session start after the horizon (seven days "
            "by default), keeping the report of its last stop when it had one. If "
            "you know these are over, run `metaensemble reconcile` from the project "
            "root to close them now, also as `unknown`. If they keep appearing, "
            "check C2 (hook wiring)."
        )
    if unreadable:
        remediation_parts.append(
            "Unparseable sidecars cannot be settled by any hook or by "
            "`metaensemble reconcile`; inspect and delete (or repair) them by hand."
        )

    return CheckResult(
        check_id="C13",
        title="Pending sidecar hygiene",
        status="WARN",
        detail="; ".join(problems) + ".",
        remediation="\n".join(remediation_parts),
    )


def check_state_outside_projects() -> CheckResult:
    """C14: state in places that never adopted the framework, and projects
    adopted by an earlier version that have not been migrated.

    Reads only. Nothing listed is changed or removed.
    """
    title = "No project state outside adopted projects"
    try:
        from metaensemble.lib.migration import find_nearby_state
        from metaensemble.lib.project import has_legacy_adoption

        root, _state, adopted = _doctor_project()
        nearby = find_nearby_state(root, look_inside=adopted or has_legacy_adoption(root))
    except Exception as exc:
        return CheckResult(check_id="C14", title=title, status="WARN",
                           detail=f"Could not look for state folders: {exc}.")
    if not nearby.strays and not nearby.legacy_projects:
        detail = "No state folder outside an adopted project, and no project waiting to be migrated."
        if not nearby.complete:
            detail += " The search inside this project stopped at its limit."
        return CheckResult(check_id="C14", title=title, status="OK", detail=detail)

    parts: list[str] = []
    if nearby.strays:
        shown = []
        for stray in nearby.strays[:8]:
            if stray.runs:
                held = f"holds {stray.runs} Run(s)"
            elif stray.has_ledger and stray.runs is None:
                held = "holds a Ledger that cannot be read"
            else:
                held = "holds no Runs"
            if stray.unrecognized:
                held += "; carries an adoption record this machine did not make"
            shown.append(f"{stray.path} ({stray.where}; {held})")
        more = f"; and {len(nearby.strays) - 8} more" if len(nearby.strays) > 8 else ""
        parts.append(
            f"{len(nearby.strays)} state folder(s) in places that never adopted the framework: "
            + "; ".join(shown) + more
        )
    if nearby.legacy_projects:
        shown_projects = ", ".join(str(path) for path in nearby.legacy_projects[:8])
        more = f", and {len(nearby.legacy_projects) - 8} more" if len(nearby.legacy_projects) > 8 else ""
        parts.append(
            f"{len(nearby.legacy_projects)} other project(s) adopted by an earlier version and not "
            f"migrated: {shown_projects}{more}"
        )
    return CheckResult(
        check_id="C14",
        title=title,
        status="WARN",
        detail=". ".join(parts) + ".",
        remediation=(
            "Nothing listed here is changed automatically.\n"
            "- A project adopted by an earlier version: run `metaensemble migrate` in it.\n"
            "- A state folder that holds no Runs is a leftover and can be deleted.\n"
            "- One that holds Runs: keep it as an archive, or run `metaensemble adopt` there if "
            "the folder should be a project.\n"
            "- One with an adoption record this machine did not make: run `metaensemble adopt` "
            "there if you trust it."
        ),
    )


def check_launcher_isolation() -> CheckResult:
    """C15: the launcher runs the installed version wherever the session is."""
    from metaensemble.lib.topology import runner_isolates_cwd

    title = "Launcher runs the installed version from any folder"
    isolates = runner_isolates_cwd()
    if isolates is None:
        return CheckResult(
            check_id="C15", title=title, status="SKIP",
            detail="No launcher at `~/.metaensemble/runtime/bin/me-run` to inspect (see C9).",
        )
    if isolates:
        return CheckResult(
            check_id="C15", title=title, status="OK",
            detail="The launcher keeps the session's folder off Python's import path.",
        )
    return CheckResult(
        check_id="C15",
        title=title,
        status="WARN",
        detail=(
            "The launcher starts Python with `-m`, which looks in the current folder first. A "
            "session started in a folder that holds a `metaensemble` package runs that copy and "
            "not the installed version."
        ),
        remediation="Run `metaensemble user-setup` again to regenerate the launcher.",
    )


def check_leftover_markers(*, fix: bool = False) -> CheckResult:
    """C16: dispatch markers written by versions before 0.4.0.

    This version reads none. `--fix` removes the ones that point at a folder
    that no longer exists or at a project on this version. A marker for a
    project still on an earlier version is left alone.
    """
    title = "No dispatch markers left by earlier versions"
    try:
        from metaensemble.lib.migration import read_marker_facts

        facts = read_marker_facts(None)
    except Exception as exc:
        return CheckResult(check_id="C16", title=title, status="WARN",
                           detail=f"Could not inspect dispatch markers: {exc}.")
    if not facts.total:
        return CheckResult(check_id="C16", title=title, status="OK",
                           detail="No dispatch markers from earlier versions.")
    dead = facts.removable
    kept = facts.total - len(dead)
    if fix and dead:
        removed = 0
        for path in dead:
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        remaining = facts.total - removed
        return CheckResult(
            check_id="C16",
            title=title,
            status="OK" if not remaining else "WARN",
            detail=(
                f"Removed {removed} dispatch marker(s) that no longer meant anything."
                + (f" {remaining} remain: they point at a project still on an earlier version." if remaining else "")
            ),
            fixed=not remaining,
        )
    detail = (
        f"{facts.total} dispatch marker(s) left by earlier versions under "
        "`~/.metaensemble/state/active-dispatches/`. This version reads none. "
        f"{len(dead)} point at a folder that no longer exists or at a project on this version"
    )
    detail += f"; {kept} point at a project still on an earlier version and are left alone." if kept else "."
    return CheckResult(
        check_id="C16",
        title=title,
        status="WARN",
        detail=detail,
        remediation=(
            "Run `metaensemble doctor --fix` to remove the ones that no longer mean anything."
            if dead else "Migrate the projects they point at; `metaensemble migrate` removes them."
        ),
    )


def _latest_runtime_version(db_path: Path) -> str | None:
    import sqlite3

    if not db_path.is_file():
        return None
    uri = f"{db_path.resolve(strict=False).as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "runtime_version" not in columns:
                return None
            row = conn.execute(
                "SELECT runtime_version FROM runs WHERE runtime_version IS NOT NULL "
                "ORDER BY ended_ts DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] else None


def check_runtime_version() -> CheckResult:
    """C17: the runtime version the recorded Runs came from, against the
    versions this release was tested on.

    Read from the Ledger: each Run records the runtime version that produced
    it. A version this release was not tested on is not a failure. Where the
    runtime does not send what the hooks read, a Run is recorded as `unknown`.
    """
    from metaensemble.lib.compat import RUNTIME_NAME, TESTED_RUNTIME_VERSIONS, same_release_line

    title = "Runtime version against the versions this release was tested on"
    tested = ", ".join(TESTED_RUNTIME_VERSIONS)
    seen = _latest_runtime_version(_doctor_project()[1] / "department.db")
    if seen is None:
        return CheckResult(
            check_id="C17", title=title, status="OK",
            detail=f"Tested on {RUNTIME_NAME} {tested}. No Run recorded here says which version this machine runs.",
        )
    if seen in TESTED_RUNTIME_VERSIONS:
        return CheckResult(
            check_id="C17", title=title, status="OK",
            detail=f"Tested on {RUNTIME_NAME} {tested}, which produced the most recent Run here.",
        )
    untested = (
        f"Tested on {RUNTIME_NAME} {tested}. The most recent Run here came from {seen}, which was not "
        "tested. Where the runtime does not send what the hooks read, a Run is recorded as `unknown` "
        "and nothing is guessed."
    )
    if same_release_line(seen):
        return CheckResult(check_id="C17", title=title, status="OK", detail=untested)
    return CheckResult(
        check_id="C17",
        title=title,
        status="WARN",
        detail=untested + " It is also a different release line from the tested one.",
        remediation=(
            "Dispatch once and read the Run with `metaensemble ledger recent`. An outcome of "
            "`unknown` on a Run that finished means this version does not read that runtime's events."
        ),
    )


def run_doctor(*, fix: bool = False) -> DoctorReport:
    """Run every check; optionally apply safe fixes.

    C1 and C6 are SKIPs (deprecated, kept for ID stability).
    C9 covers runtime vendoring health.
    C12 covers install-topology (non-editable, non-load-bearing on dev source).
    C13 covers pending-sidecar hygiene (quarantined + long-pending sidecars).
    C14 lists state outside adopted projects and projects awaiting migration.
    C15 covers the launcher, C16 leftover dispatch markers, C17 the runtime version.
    """
    return DoctorReport(results=[
        check_pth_files(fix=fix),
        check_hook_wiring(),
        check_schemas(),
        check_project_state(),
        check_hook_log(),
        check_venv_entry_point(),
        check_window_capacity_calibrated(),
        check_command_namespacing(),
        check_runtime_vendored(),
        check_ledger_recording_health(),
        check_catalog_hygiene(),
        check_install_topology(),
        check_pending_sidecar_hygiene(),
        check_state_outside_projects(),
        check_launcher_isolation(),
        check_leftover_markers(fix=fix),
        check_runtime_version(),
    ])


def render_report(report: DoctorReport) -> str:
    """Render a Markdown digest for the Principal.

    Status is text-only (no glyphs) so the output renders consistently in
    every terminal and pipes cleanly into logs. The closing summary is
    *action-oriented*: when WARNs reflect setup steps that have not yet
    happened (no hooks registered, no project state), we say
    "N setup steps remaining" with the specific commands to run, rather
    than "clean (N warnings) — no failures detected", which read as
    "ready to go" even when the system was not yet installed.
    """
    lines = ["## MetaEnsemble doctor"]
    for r in report.results:
        suffix = " (fixed)" if r.fixed else ""
        lines.append(f"\n### [{r.status}] {r.check_id} — {r.title}{suffix}")
        lines.append(r.detail)
        if r.remediation and not r.fixed:
            lines.append("")
            lines.append("**Remediation:**")
            lines.append(r.remediation)
    lines.append("")

    by_id = {r.check_id: r for r in report.results}
    n_fail = sum(1 for r in report.results if r.status == "FAIL")
    n_warn = sum(1 for r in report.results if r.status == "WARN")

    # Recognize the "setup not yet done" pattern: hook wiring missing
    # and/or project state missing. Surface as setup steps, not warnings.
    setup_steps: list[str] = []
    c2 = by_id.get("C2")
    c4 = by_id.get("C4")
    if c2 and c2.status == "WARN" and ("no hook entries" in c2.detail or "not found" in c2.detail):
        setup_steps.append("Run `metaensemble user-setup --layout=namespaced` (or `--layout=top-level`) to register the lifecycle hooks.")
    if c4 and c4.status == "WARN" and "does not exist" in c4.detail:
        setup_steps.append("Run `metaensemble adopt` from your project root (or `metaensemble init` if you only want project state).")
    if c4 and c4.status == "WARN" and "adopted by an earlier version" in c4.detail:
        setup_steps.append("Run `metaensemble migrate` from your project root (`--dry-run` first shows what it does).")

    if n_fail:
        lines.append(
            f"**Status: {n_fail} failure(s), {n_warn} warning(s).** "
            "Address failures before the next install or dispatch."
        )
    elif setup_steps:
        lines.append(f"**Status: {len(setup_steps)} setup step(s) remaining.**")
        for s in setup_steps:
            lines.append(f"- {s}")
    elif n_warn:
        lines.append(f"**Status: clean ({n_warn} warning(s)).** No failures detected.")
    else:
        lines.append("**Status: clean.** All checks passed.")
    return "\n".join(lines)
