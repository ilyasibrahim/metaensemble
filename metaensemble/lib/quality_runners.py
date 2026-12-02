"""Tool wrappers for the five quality-gate axes.

Each runner takes the files a Run produced and the axis's config slice, and
returns a `QualityAxis`: a gate state, findings, a raw score and a status.
The status says whether the check ran at all. A check that could not run
(tool not installed, no file in scope, timed out) is `not_run` with the
reason; it is never reported as clear.

Three rules hold for every runner:

- **Files are resolved against the project root**, not against the folder the
  hook happens to run in. A declared file that is not there is not checked,
  and the axis says so.
- **Tools run in the project root**, with the project's own environment when
  it has one (`.venv/` or `venv/`), so a test suite imports the project's
  dependencies and not the runtime interpreter's.
- **Correctness is judged by the test command's exit status.** "Pass" needs
  exit 0 with at least one test collected.

Non-Python deliverables are covered by `run_configured_command`: each axis
can carry a user-configured command (quality.yaml `axis_commands`) whose
exit code stands in for the Python tool, so a JS/TS dispatch is still
checked across the same five axes.

Correctness runs the project's whole suite, because a change can break a
test far from the file it touched. Projects with expensive suites can
disable the axis with `correctness.enabled: false` in quality.yaml, or raise
`correctness.timeout_seconds`.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

from metaensemble.lib.config import AxisCommand, AxisConfig
from metaensemble.lib.cost_gate import GateState
from metaensemble.lib.quality_gate import (
    STATUS_DISABLED,
    STATUS_FAILED,
    STATUS_NOT_RUN,
    STATUS_PASSED,
    QualityAxis,
)

AXIS_NAMES = ("correctness", "security", "maintainability", "complexity", "coverage")


# --- Helpers ------------------------------------------------------------

def _project_bin_dirs(project_root: Path | None) -> list[Path]:
    """Bin folders of the project's own virtual environment, if it has one."""
    if project_root is None:
        return []
    return [
        d for d in (project_root / ".venv" / "bin", project_root / "venv" / "bin")
        if d.is_dir()
    ]


def _tool_available(name: str, project_root: Path | None = None) -> str | None:
    """Return the full path to the tool, or None if not installed.

    Looks in three places, in order: (1) the project's own virtual
    environment, so tests import the project's dependencies; (2) the bin
    directory of the running interpreter; (3) the system PATH.
    """
    for bin_dir in _project_bin_dirs(project_root):
        candidate = bin_dir / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    venv_candidate = Path(sys.executable).parent / name
    if venv_candidate.exists() and os.access(venv_candidate, os.X_OK):
        return str(venv_candidate)
    return shutil.which(name)


def resolve_files(files: list[Path], project_root: Path) -> tuple[list[Path], list[Path]]:
    """Resolve declared files against the project root.

    Returns `(present, missing)`, both absolute. Relative paths are relative
    to the project, never to the hook's working directory.
    """
    present: list[Path] = []
    missing: list[Path] = []
    seen: set[Path] = set()
    for f in files:
        path = Path(f)
        path = path if path.is_absolute() else Path(project_root) / path
        if path in seen:
            continue
        seen.add(path)
        (present if path.is_file() else missing).append(path)
    return present, missing


def _python_files(files: list[Path], project_root: Path | None = None) -> list[Path]:
    """The declared `.py` files that exist, resolved against the project root."""
    root = Path(project_root) if project_root is not None else Path.cwd()
    present, _missing = resolve_files(files, root)
    return [f for f in present if f.suffix == ".py"]


def _scope(files: list[Path], project_root: Path) -> tuple[list[Path], str | None]:
    """Python files to check, or the reason there are none."""
    present, missing = resolve_files(files, project_root)
    py_present = [f for f in present if f.suffix == ".py"]
    if py_present:
        return py_present, None
    py_missing = [f for f in missing if f.suffix == ".py"]
    if py_missing:
        names = ", ".join(f.name for f in py_missing[:3])
        more = f" (+{len(py_missing) - 3} more)" if len(py_missing) > 3 else ""
        return [], f"file not found in the project: {names}{more}"
    if not files:
        return [], "no files to check"
    return [], "no Python files in scope"


def _run(cmd: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a subprocess and capture text output. Never raises on non-zero exit;
    the caller inspects returncode and parses stdout/stderr."""
    return subprocess.run(  # nosec B603
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _skipped(name: str, reason: str, *, status: str = STATUS_NOT_RUN) -> QualityAxis:
    """Build an axis recording why a runner did not execute.

    A skipped axis does not influence the gate's worst-of-axes calculation,
    and it is never counted as passed.
    """
    return QualityAxis(name=name, state=GateState.AUTO, findings=(reason,), raw=None, status=status)


def _disabled(name: str) -> QualityAxis:
    return _skipped(name, f"{name} axis disabled in quality.yaml", status=STATUS_DISABLED)


def _ran(name: str, state: GateState, findings: tuple[str, ...], raw: float) -> QualityAxis:
    status = STATUS_PASSED if state == GateState.AUTO else STATUS_FAILED
    return QualityAxis(name=name, state=state, findings=findings, raw=raw, status=status)


# --- Axis 1: Correctness (pytest) -------------------------------------

_COUNT_RE = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)")


def _pytest_counts(output: str) -> dict[str, int]:
    """Read the counts from pytest's last summary line. Informational only:
    the verdict comes from the exit status."""
    counts: dict[str, int] = {}
    for line in reversed(output.splitlines()):
        found = _COUNT_RE.findall(line)
        if found:
            for number, label in found:
                counts[label.rstrip("s") if label.startswith("error") else label] = int(number)
            break
    return counts


def coverage_data_path(scratch_dir: Path | None) -> Path | None:
    """Where the correctness run leaves coverage data for the coverage axis."""
    if scratch_dir is None:
        return None
    return Path(scratch_dir) / "gate" / "coverage.dat"


def run_correctness(
    files: list[Path], config: AxisConfig, project_root: Path, scratch_dir: Path | None = None
) -> QualityAxis:
    """Run the project's test suite and judge it by its exit status.

    pytest's exit status is the verdict: 0 is a pass (with at least one test
    collected), 1 means tests failed, 2 means the run did not complete
    (typically a collection error), 5 means no tests were collected. The
    summary line only supplies the counts shown in the findings.

    When the coverage tool sits beside pytest and a scratch directory is
    given, the suite runs under coverage, so the coverage axis has fresh data
    for this exact run.
    """
    if not config.enabled:
        return _disabled("correctness")
    _py_files, reason = _scope(files, project_root)
    if reason:
        return _skipped("correctness", reason)

    pytest = _tool_available("pytest", project_root) or _tool_available("py.test", project_root)
    if pytest is None:
        return _skipped("correctness", "pytest not installed")

    cmd = [pytest, "--tb=no", "-q", "--no-header"]
    data_file = coverage_data_path(scratch_dir)
    coverage_bin = Path(pytest).parent / "coverage"
    if data_file is not None and coverage_bin.exists() and os.access(coverage_bin, os.X_OK):
        try:
            data_file.parent.mkdir(parents=True, exist_ok=True)
            data_file.unlink(missing_ok=True)
            cmd = [str(coverage_bin), "run", f"--data-file={data_file}", "-m", "pytest",
                   "--tb=no", "-q", "--no-header"]
        except OSError:
            data_file = None

    timeout = int(config.get("timeout_seconds", 120))
    try:
        result = _run(cmd, cwd=project_root, timeout=timeout)
    except subprocess.TimeoutExpired:
        return _skipped("correctness", f"test suite timed out after {timeout}s")
    except OSError as exc:
        return _skipped("correctness", f"test command failed to start: {exc}")

    counts = _pytest_counts((result.stdout or "") + "\n" + (result.stderr or ""))
    passed = counts.get("passed", 0)
    failures = counts.get("failed", 0) + counts.get("error", 0)
    notify_at = int(config.get("notify_failures", 1))
    block_at = int(config.get("block_failures", 3))
    code = result.returncode

    if code == 0:
        if passed == 0 and not counts:
            return _skipped("correctness", "test command exited 0 but reported no tests")
        return _ran("correctness", GateState.AUTO, (f"{passed} test(s) passed",), 0.0)
    if code == 5:
        return _skipped("correctness", "no tests were collected")
    if code == 1:
        failures = max(failures, 1)
        state = GateState.BLOCK if failures >= block_at else (
            GateState.NOTIFY if failures >= notify_at else GateState.AUTO
        )
        if state == GateState.AUTO:
            # A failing suite is never a pass, whatever the thresholds say.
            state = GateState.NOTIFY
        return _ran("correctness", state, (f"{failures} test failure(s), {passed} passed",), float(failures))
    # 2: interrupted or collection error. 3: internal error. 4: usage error.
    detail = {
        2: "the test run did not complete (collection error or interruption)",
        3: "pytest reported an internal error",
        4: "pytest reported a usage error",
    }.get(code, f"test command exited {code}")
    if failures:
        detail += f"; {failures} error(s) reported"
    return _ran("correctness", GateState.BLOCK, (detail,), float(max(failures, 1)))


# --- Axis 2: Security (bandit + pip-audit) ----------------------------

_BANDIT_SEVERITY = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
_SEVERITY_TO_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def run_security(
    files: list[Path], config: AxisConfig, project_root: Path
) -> QualityAxis:
    """Run bandit on changed Python files. Classify by highest severity."""
    if not config.enabled:
        return _disabled("security")
    bandit = _tool_available("bandit", project_root)
    if bandit is None:
        return _skipped("security", "bandit not installed")
    py_files, reason = _scope(files, project_root)
    if reason:
        return _skipped("security", reason)

    cmd = [bandit, "-q", "-f", "json", *[str(p) for p in py_files]]
    try:
        result = _run(cmd, cwd=project_root, timeout=60)
    except subprocess.TimeoutExpired:
        return _skipped("security", "bandit timed out after 60s")
    except OSError as exc:
        return _skipped("security", f"bandit failed to start: {exc}")
    if not result.stdout.strip():
        return _skipped("security", "bandit produced no output")

    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        return _skipped("security", "bandit output not parseable")

    results = report.get("results", [])
    highest_rank = -1
    findings_list: list[str] = []
    for item in results:
        sev = (item.get("issue_severity") or "").upper()
        rank = _BANDIT_SEVERITY.get(sev, -1)
        highest_rank = max(highest_rank, rank)
        if len(findings_list) < 3:
            findings_list.append(
                f"{sev.lower()}: {item.get('test_name','?')} "
                f"({Path(item.get('filename','?')).name}:{item.get('line_number','?')})"
            )

    notify_rank = _SEVERITY_TO_RANK.get(str(config.get("notify_severity", "medium")), 1)
    block_rank = _SEVERITY_TO_RANK.get(str(config.get("block_severity", "high")), 2)

    if highest_rank >= block_rank:
        state = GateState.BLOCK
    elif highest_rank >= notify_rank:
        state = GateState.NOTIFY
    else:
        state = GateState.AUTO

    if not findings_list:
        findings_list = [f"{len(results)} bandit finding(s) below NOTIFY threshold"]
    return _ran("security", state, tuple(findings_list), float(len(results)))


# --- Axis 3: Maintainability (ruff) ------------------------------------

def run_maintainability(
    files: list[Path], config: AxisConfig, project_root: Path
) -> QualityAxis:
    """Run ruff on changed Python files. Classify by issue count.

    Mapped to SonarQube-style A/B/C/D/E grades using the issue-count
    thresholds in `quality.yaml`. The grade is informational; the
    state is what the gate aggregator consumes.
    """
    if not config.enabled:
        return _disabled("maintainability")
    ruff = _tool_available("ruff", project_root)
    if ruff is None:
        return _skipped("maintainability", "ruff not installed")
    py_files, reason = _scope(files, project_root)
    if reason:
        return _skipped("maintainability", reason)

    cmd = [ruff, "check", "--output-format=json", *[str(p) for p in py_files]]
    try:
        result = _run(cmd, cwd=project_root, timeout=30)
    except subprocess.TimeoutExpired:
        return _skipped("maintainability", "ruff timed out after 30s")
    except OSError as exc:
        return _skipped("maintainability", f"ruff failed to start: {exc}")
    try:
        issues = json.loads(result.stdout) if result.stdout.strip() else []
    except json.JSONDecodeError:
        return _skipped("maintainability", "ruff output not parseable")
    if not isinstance(issues, list):
        return _skipped("maintainability", "ruff output not parseable")

    count = len(issues)
    notify_at = int(config.get("notify_issues", 6))
    block_at = int(config.get("block_issues", 16))
    if count >= block_at:
        state = GateState.BLOCK
    elif count >= notify_at:
        state = GateState.NOTIFY
    else:
        state = GateState.AUTO

    findings_list: list[str] = []
    for it in issues[:3]:
        loc = it.get("location") or {}
        findings_list.append(
            f"{it.get('code','?')}: {it.get('message','?')} "
            f"({Path(it.get('filename','?')).name}:{loc.get('row','?')})"
        )
    if not findings_list:
        findings_list = ["no linter issues on changed files"]

    return _ran("maintainability", state, tuple(findings_list), float(count))


# --- Axis 4: Complexity (radon) ---------------------------------------

def run_complexity(
    files: list[Path], config: AxisConfig, project_root: Path
) -> QualityAxis:
    """Run radon's cyclomatic-complexity check on changed Python files."""
    if not config.enabled:
        return _disabled("complexity")
    radon = _tool_available("radon", project_root)
    if radon is None:
        return _skipped("complexity", "radon not installed")
    py_files, reason = _scope(files, project_root)
    if reason:
        return _skipped("complexity", reason)

    cmd = [radon, "cc", "-j", "-nc", *[str(p) for p in py_files]]
    try:
        result = _run(cmd, cwd=project_root, timeout=30)
    except subprocess.TimeoutExpired:
        return _skipped("complexity", "radon timed out after 30s")
    except OSError as exc:
        return _skipped("complexity", f"radon failed to start: {exc}")
    try:
        report = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError:
        return _skipped("complexity", "radon output not parseable")
    if not isinstance(report, dict):
        return _skipped("complexity", "radon output not parseable")

    notify_above = int(config.get("notify_above", 10))
    block_above = int(config.get("block_above", 15))
    max_complexity = 0
    findings_list: list[str] = []
    for path, entries in report.items():
        if not isinstance(entries, list):
            # radon reports a file it could not parse as {"error": "..."}.
            return _skipped("complexity", f"radon could not read {Path(path).name}")
        for entry in entries:
            complexity = int(entry.get("complexity", 0))
            if complexity > max_complexity:
                max_complexity = complexity
            if complexity > notify_above and len(findings_list) < 3:
                findings_list.append(
                    f"{entry.get('name','?')} cc={complexity} "
                    f"({Path(path).name}:{entry.get('lineno','?')})"
                )

    if max_complexity > block_above:
        state = GateState.BLOCK
    elif max_complexity > notify_above:
        state = GateState.NOTIFY
    else:
        state = GateState.AUTO

    if not findings_list:
        findings_list = [f"max cyclomatic complexity on changed code = {max_complexity}"]
    return _ran("complexity", state, tuple(findings_list), float(max_complexity))


# --- Axis 5: Coverage (coverage.py) -----------------------------------

def run_coverage(
    files: list[Path], config: AxisConfig, project_root: Path, scratch_dir: Path | None = None
) -> QualityAxis:
    """Classify line coverage against the project's absolute floor.

    The data comes from the correctness run of this same gate when the suite
    ran under coverage, otherwise from the project's own `.coverage` file.
    With no data the axis did not run, and says so.
    """
    if not config.enabled:
        return _disabled("coverage")
    coverage_bin = _tool_available("coverage", project_root)
    if coverage_bin is None:
        return _skipped("coverage", "coverage.py not installed")

    fresh = coverage_data_path(scratch_dir)
    if fresh is not None and fresh.exists():
        data_args = [f"--data-file={fresh}"]
        source = "this run's test suite"
    elif (project_root / ".coverage").exists():
        data_args = []
        source = "the project's last coverage run"
    else:
        return _skipped(
            "coverage",
            "no coverage data: the suite did not run under coverage and the project has no .coverage file",
        )

    cmd = [coverage_bin, "json", "--quiet", *data_args, "-o", "-"]
    try:
        result = _run(cmd, cwd=project_root, timeout=30)
    except subprocess.TimeoutExpired:
        return _skipped("coverage", "coverage report timed out after 30s")
    except OSError as exc:
        return _skipped("coverage", f"coverage failed to start: {exc}")
    try:
        report = json.loads(result.stdout) if result.stdout.strip() else None
    except json.JSONDecodeError:
        return _skipped("coverage", "coverage json output not parseable")
    totals = report.get("totals") if isinstance(report, dict) else None
    if not isinstance(totals, dict) or "percent_covered" not in totals:
        return _skipped("coverage", "coverage produced no totals")

    percent = float(totals["percent_covered"])
    block_below = float(config.get("block_absolute_below", 80.0))

    if percent < block_below:
        state = GateState.BLOCK
        findings = (f"line coverage {percent:.1f}% below floor {block_below:.0f}% (from {source})",)
    elif percent < block_below + 5:
        state = GateState.NOTIFY
        findings = (f"line coverage {percent:.1f}% within 5pp of the floor (from {source})",)
    else:
        state = GateState.AUTO
        findings = (f"line coverage {percent:.1f}% (from {source})",)

    return _ran("coverage", state, findings, percent)


# --- Configured axis commands (non-Python deliverables) ---------------

# Nonzero exit maps to the axis's configured escalation, never straight
# to BLOCK by default: a failing user command is a signal, not a verdict.
_STATE_ON_FAIL = {
    "notify": GateState.NOTIFY,
    "block": GateState.BLOCK,
}

_CMD_TAIL_LINES = 5
_CMD_LINE_CHARS = 200


def run_configured_command(
    axis_name: str, command: AxisCommand, project_root: Path
) -> QualityAxis:
    """Run a user-configured axis command from the project root.

    Exit 0 passes the axis; nonzero maps to the axis's `state_on_fail`
    with the command and the tail of its output as findings. A missing
    binary, an unparseable command, or a timeout leaves the axis `not_run`
    with a reason: the gate never invents confidence it does not have.

    The command is shlex-split and run without a shell, so pipes and
    `&&` chains belong in a script the command invokes.
    """
    name = f"{axis_name}:cmd"
    try:
        argv = shlex.split(command.cmd)
    except ValueError as exc:
        return _skipped(name, f"could not parse command {command.cmd!r}: {exc}")
    if not argv:
        return _skipped(name, "empty command")
    if shutil.which(argv[0]) is None and not (project_root / argv[0]).exists():
        return _skipped(name, f"command not found: {argv[0]}")

    try:
        result = _run(argv, cwd=project_root, timeout=command.timeout)
    except subprocess.TimeoutExpired:
        return _skipped(
            name, f"command timed out after {command.timeout}s: {command.cmd}"
        )
    except OSError as exc:
        return _skipped(name, f"command failed to start: {exc}")

    if result.returncode == 0:
        return _ran(name, GateState.AUTO, (f"`{command.cmd}` exited 0",), 0.0)

    state = _STATE_ON_FAIL.get(command.state_on_fail, GateState.NOTIFY)
    findings = [f"`{command.cmd}` exited {result.returncode}"]
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    tail = [ln.strip() for ln in output.splitlines() if ln.strip()]
    findings.extend(ln[:_CMD_LINE_CHARS] for ln in tail[-_CMD_TAIL_LINES:])
    return _ran(name, state, tuple(findings), float(result.returncode))


# --- Driver -----------------------------------------------------------

def run_all_axes(
    files: list[Path], config, project_root: Path, scratch_dir: Path | None = None
) -> tuple[QualityAxis, ...]:
    """Run every configured axis and return the per-axis results in order.

    `config` is a `QualityConfig`. The five axes are always returned, in
    order, each with its own status, so a result always shows what ran and
    what did not.

    `scratch_dir` is a folder inside the project's state where the
    correctness run can leave coverage data for the coverage axis. Without
    it the suite runs plainly and coverage falls back to the project's own
    `.coverage` file.

    When the merged config carries `axis_commands` AND the deliverable set
    includes non-Python files, the configured command for each axis runs
    too, under the distinct name `<axis>:cmd`, so a mixed .py + .ts dispatch
    records both verdicts. Axis-command entries the loader dropped surface
    here as not-run notes rather than vanishing.
    """
    project_root = Path(project_root)
    # Coverage data left by an earlier Run must never be read as this Run's.
    stale = coverage_data_path(scratch_dir)
    if stale is not None:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
    axes: list[QualityAxis] = [
        run_correctness(files, config.correctness, project_root, scratch_dir),
        run_security(files, config.security, project_root),
        run_maintainability(files, config.maintainability, project_root),
        run_complexity(files, config.complexity, project_root),
        run_coverage(files, config.coverage, project_root, scratch_dir),
    ]
    present, _missing = resolve_files(files, project_root)
    if any(f.suffix != ".py" for f in present) or any(Path(f).suffix != ".py" for f in files):
        for axis_name, command in config.axis_commands.items():
            axes.append(run_configured_command(axis_name, command, project_root))
        for axis_name, reason in config.ignored_axis_commands:
            axes.append(_skipped(f"{axis_name}:cmd", reason))
    return tuple(axes)
