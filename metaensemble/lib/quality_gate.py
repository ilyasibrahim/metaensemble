"""Quality gate — verification companion to the cost gate.

The cost gate (`cost_gate.py`) decides whether a *proposed* dispatch is
affordable given window pressure and run size. The quality gate decides
whether the Deliverable an Executor *produced* clears five quality axes
the productive-engineering literature has converged on:

    Axis 1 — correctness        (the test command's exit status)
    Axis 2 — security           (bandit + pip-audit)
    Axis 3 — maintainability    (ruff)
    Axis 4 — complexity         (radon cyclomatic)
    Axis 5 — coverage delta     (coverage.py)

Each axis returns AUTO, NOTIFY, or BLOCK against configurable thresholds
that default to industry-anchored values (SonarQube *Sonar Way*, Snyk
medium-severity default, NISTIR 8397's 80% coverage floor, McCabe's
10-and-15 complexity bands, DORA's elite CFR under 15%). The final gate
state is the worst of the available axes. Irreversibility and novelty
are not part of the quality gate; those remain cost-gate concerns.

The gate fires as a PostToolUse hook on the Agent tool. Quality is a
property of *output*, so the gate cannot evaluate before the Run
completes; that is the inversion of the cost gate's pre-flight check.

Every axis carries a status of its own: `passed`, `failed`, `not_run` (with
the reason: tool not installed, no files in scope, timed out) or `disabled`.
An axis that did not run never counts as clear. The gate state is computed
from the axes that ran, and `verified_state` says how far the result goes:
`verified` only when every enabled axis ran and passed.

See ARCHITECTURE.md §10 for the design choices below; the defaults
encoded in `metaensemble/lib/config.py` anchor on SonarQube, Snyk, NISTIR
8397, McCabe, and DORA.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from metaensemble.lib.cost_gate import GateState


# --- Axis statuses ------------------------------------------------------

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_NOT_RUN = "not_run"
STATUS_DISABLED = "disabled"

# How far a gate result goes. Mirrors the Ledger's `verified_state` column.
VERIFIED = "verified"          # every enabled axis ran and passed
VERIFIED_FAILED = "failed"     # an axis ran and did not pass
VERIFIED_PARTIAL = "partial"   # nothing failed, but an enabled axis did not run
VERIFIED_NOT_RUN = "not_run"   # no axis ran


# --- Decision objects ---------------------------------------------------

@dataclass(frozen=True)
class QualityAxis:
    """One axis's contribution to the gate decision.

    `state` is its individual verdict; `findings` are short human-readable
    strings the BLOCK surface can show; `raw` carries the numeric value
    (defect count, complexity number, coverage percentage) for telemetry.

    `status` says whether the check ran at all: `passed`, `failed`, `not_run`
    or `disabled`. When it is not given it is derived: an axis whose state is
    NOTIFY or BLOCK ran and failed; an AUTO axis with no `raw` value did not
    run; an AUTO axis with one ran and passed.
    """

    name: str
    state: GateState
    findings: tuple[str, ...] = ()
    raw: float | None = None
    status: str | None = None

    def __post_init__(self) -> None:
        if self.status is None:
            if self.state != GateState.AUTO:
                derived = STATUS_FAILED
            elif self.raw is None:
                derived = STATUS_NOT_RUN
            else:
                derived = STATUS_PASSED
            object.__setattr__(self, "status", derived)

    @property
    def ran(self) -> bool:
        return self.status in (STATUS_PASSED, STATUS_FAILED)


@dataclass(frozen=True)
class QualityGateDecision:
    """Aggregated outcome across the configured axes.

    `state` is the worst of the available axes; `axes` records each axis's
    individual contribution (including the skipped ones, marked AUTO with a
    `tool not installed` finding); `options` is the four-option surface
    presented to the Principal on NOTIFY or BLOCK; `summary` is the
    one-paragraph English block the hook writes back to the Coordinator.
    """

    state: GateState
    axes: tuple[QualityAxis, ...]
    options: tuple[dict, ...] = ()
    summary: str = ""
    verified_state: str = VERIFIED_NOT_RUN


# --- Aggregation -------------------------------------------------------

_STATE_RANK = {
    GateState.AUTO: 0,
    GateState.NOTIFY: 1,
    GateState.BLOCK: 2,
}


def worst_state(axes: Iterable[QualityAxis]) -> GateState:
    """Pick the worst state across the axes that ran. None ran: AUTO."""
    worst = GateState.AUTO
    for axis in axes:
        if _STATE_RANK[axis.state] > _STATE_RANK[worst]:
            worst = axis.state
    return worst


def verified_state_of(axes: Iterable[QualityAxis]) -> str:
    """How far the gate result goes, from the per-axis statuses."""
    axes = tuple(axes)
    ran = [a for a in axes if a.ran]
    if not ran:
        return VERIFIED_NOT_RUN
    if any(a.status == STATUS_FAILED for a in ran):
        return VERIFIED_FAILED
    if any(a.status == STATUS_NOT_RUN for a in axes):
        return VERIFIED_PARTIAL
    return VERIFIED


# Standard option set the gate surfaces to the Principal. The cost gate
# offers cost-shaped options (drop tier, split, pause); the quality gate
# offers quality-shaped options (accept-and-log, peer review, re-dispatch
# with stricter constraints, split).
_QUALITY_OPTIONS = (
    {
        "id": 1,
        "label": "Accept the Deliverable as-is — log the override in the Ledger",
    },
    {
        "id": 2,
        "label": "Send to peer review — a second Executor of a different Role checks the findings",
    },
    {
        "id": 3,
        "label": "Re-dispatch with the findings folded into the Manifest's acceptance criteria",
    },
    {
        "id": 4,
        "label": "Split — dispatch the remediation as a separate Task",
    },
)


# The same list under the name other modules use. The option numbers are the
# ones `lib/ledger.py` maps to choices in `DECISION_CHOICES`.
QUALITY_OPTIONS = _QUALITY_OPTIONS


def _not_run_note(axes: tuple[QualityAxis, ...]) -> str:
    """Name each axis that did not run, with its reason."""
    pieces = []
    for a in axes:
        if a.status != STATUS_NOT_RUN:
            continue
        reason = a.findings[0] if a.findings else "no reason recorded"
        pieces.append(f"{a.name} ({reason})")
    return "; ".join(pieces)


def _format_summary(state: GateState, axes: tuple[QualityAxis, ...]) -> str:
    """Build a tight English summary for the Coordinator to read out.

    It says what ran and what did not. It never reports a check that did not
    run as passed.
    """
    ran = [a for a in axes if a.ran]
    skipped = _not_run_note(axes)

    if not ran:
        if skipped:
            return f"Quality gate did not run. Not run: {skipped}."
        return "Quality gate did not run: no axis is enabled."

    if state == GateState.AUTO:
        names = ", ".join(a.name for a in ran)
        if skipped:
            return (
                f"Quality gate: {len(ran)} axis(es) ran and passed ({names}). "
                f"Not run: {skipped}."
            )
        return f"Quality gate: every enabled axis ran and passed ({names})."

    failed = [a for a in ran if a.state != GateState.AUTO]
    pieces = []
    for a in failed:
        if a.findings:
            head = a.findings[0]
            extra = f" (+{len(a.findings) - 1} more)" if len(a.findings) > 1 else ""
            pieces.append(f"{a.name} → {a.state.value}: {head}{extra}")
        else:
            pieces.append(f"{a.name} → {a.state.value}")
    body = "; ".join(pieces)
    tail = f" Not run: {skipped}." if skipped else ""

    if state == GateState.BLOCK:
        return f"Quality gate would BLOCK this Deliverable. Failures: {body}.{tail}"
    return f"Quality gate would NOTIFY. Concerns: {body}.{tail}"


def build_decision(axes: tuple[QualityAxis, ...]) -> QualityGateDecision:
    """Aggregate per-axis results into the final decision.

    Worst-of-axes for state. Options are surfaced whenever state is NOTIFY
    or BLOCK — this is the grammar fix the Principal requested: NOTIFY no
    longer hides the choice surface, it just defaults to "proceed" rather
    than pausing.
    """
    state = worst_state(a for a in axes if a.ran)
    options = _QUALITY_OPTIONS if state != GateState.AUTO else ()
    summary = _format_summary(state, axes)
    return QualityGateDecision(
        state=state,
        axes=axes,
        options=options,
        summary=summary,
        verified_state=verified_state_of(axes),
    )
