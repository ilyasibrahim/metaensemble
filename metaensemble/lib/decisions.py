"""What the Principal decided when a gate brought something to them.

Two gates bring a matter to the Principal. The cost gate holds a dispatch
before it starts (block), or flags it as it starts (notify). The quality gate
flags a Deliverable after its Run. Each shows four numbered options. This
module records which one was chosen, and lets a dispatch the cost gate held
proceed once the Principal has chosen to let it.

A dispatch the cost gate holds is given the id its Run will carry, and the
gate's record of it keeps that id. Letting it proceed is a Decision on that
id. When the same dispatch is sent again, unchanged and in the same session,
the gate finds the Decision, takes the record out of the open ones, and lets
the dispatch start under the id it was given. One Decision lets one dispatch
through, once.

The record says that a choice was entered, when, and for which dispatch or
Run. It cannot say who entered it: the Coordinator enters the choice on the
Principal's word. `metaensemble ledger decisions` is where the Principal
reads what was entered in their name.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from metaensemble.lib.ids import uuid7
from metaensemble.lib.ledger import (
    CHOICE_PROCEED,
    DECISION_CHOICES,
    DECISION_GATE_STATES,
    GATE_COST,
    GATE_QUALITY,
    Decision,
    Ledger,
    decision_overrides,
)

# What each choice is called when it is read back to a person.
CHOICE_WORDS: dict[str, dict[str, str]] = {
    GATE_COST: {
        "proceed": "let it proceed",
        "drop_tier": "drop a model tier",
        "split": "split the Task",
        "revise": "send the Manifest back",
    },
    GATE_QUALITY: {
        "accept": "accept as it is",
        "peer_review": "send to peer review",
        "redispatch": "re-dispatch with the findings",
        "split": "split off the remediation",
    },
}

# The launcher is installed with the user-level setup and is always there for
# a session that has the hooks. `metaensemble` need not be on the session's PATH.
_LAUNCHER = '"$HOME/.metaensemble/runtime/bin/me-run"'

# An id may be given by its start. Ids made within about a minute of each
# other share their first eight characters, so fewer than that names nothing.
MIN_ID_PREFIX = 8

OPEN = "open"    # held, not yet let through
USED = "used"    # let through once already
NOTIFY = "notify"  # flagged; the dispatch went ahead


class DecisionError(ValueError):
    """The decision cannot be recorded as asked. The message says why."""


def record_command(run_id: str, gate: str) -> str:
    """The command that records a choice for this dispatch or Run."""
    return f"{_LAUNCHER} decide {run_id} --gate {gate} --option <1-4>"


def params_fingerprint(tool_input: dict[str, Any] | None) -> str:
    """The fingerprint of a dispatch call's parameters.

    Everything the call carries except its prompt (fingerprinted by itself),
    its Role (compared by name) and its `description`, which is a label. A
    dispatch sent again with another model, mode or isolation is a different
    dispatch.
    """
    rest = {
        key: value
        for key, value in (tool_input or {}).items()
        if key not in ("prompt", "subagent_type", "description")
    }
    canonical = json.dumps(rest, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def file_sha256(path: str | os.PathLike[str] | None) -> str | None:
    """The fingerprint of a file's bytes, or None when there is no file to read."""
    if not path:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


# --- The cost gate's records ---------------------------------------------------


@dataclass(frozen=True)
class GateRecord:
    """One dispatch the cost gate held or flagged, as its record file says."""

    path: Path
    status: str  # OPEN | USED | NOTIFY
    data: dict[str, Any]

    @property
    def run_id(self) -> str:
        return str(self.data.get("run_id") or "")

    @property
    def gate_state(self) -> str:
        return "notify" if self.status == NOTIFY else "block"


@dataclass(frozen=True)
class Fingerprint:
    """What makes a dispatch the same dispatch when it is sent again."""

    session_id: str
    role_id: str
    prompt_sha256: str
    manifest_id: str | None = None
    manifest_sha256: str | None = None
    params_sha256: str | None = None

    def same_work(self, data: dict[str, Any]) -> bool:
        """The same session sending the same Role the same Manifest."""
        return (
            data.get("session_id") == self.session_id
            and data.get("role_id") == self.role_id
            and data.get("manifest_id") == self.manifest_id
        )

    def differences(self, data: dict[str, Any]) -> list[str]:
        """What was changed since a dispatch for the same work was recorded."""
        changed = []
        if data.get("prompt_sha256") != self.prompt_sha256:
            changed.append("its prompt")
        if data.get("params_sha256") != self.params_sha256:
            changed.append("its parameters")
        if data.get("manifest_sha256") != self.manifest_sha256:
            changed.append("its Manifest file")
        return changed

    def matches(self, data: dict[str, Any]) -> bool:
        return self.same_work(data) and not self.differences(data)

    def as_fields(self) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "prompt_sha256": self.prompt_sha256,
            "params_sha256": self.params_sha256,
            "manifest_sha256": self.manifest_sha256,
        }


@dataclass(frozen=True)
class Approval:
    """A held dispatch the Principal chose to let proceed."""

    run_id: str
    decision_id: str
    reason: str | None
    task_id: str | None = None


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _records_in(folder: Path, status: str, pattern: str = "*.json") -> list[GateRecord]:
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.glob(pattern)):
        data = _read_record(path)
        if data is not None and data.get("run_id"):
            found.append(GateRecord(path=path, status=status, data=data))
    return found


def gate_records(state_dir: Path) -> list[GateRecord]:
    """Every dispatch the cost gate held or flagged in this project, by its record."""
    state_dir = Path(state_dir)
    return (
        _records_in(state_dir / "blocks", OPEN)
        + _records_in(state_dir / "blocks" / "used", USED)
        + _records_in(state_dir / "notifies", NOTIFY)
    )


def _grounds_were_shown(data: dict[str, Any], causes: tuple[str, ...]) -> bool:
    """True when the record names every ground the gate now holds the dispatch on."""
    shown = data.get("causes")
    return isinstance(shown, list) and set(causes) <= set(shown)


def _approved(ledger: Ledger, record: GateRecord) -> Decision | None:
    """The Decision that lets this held dispatch proceed, if that is the choice in force."""
    latest = ledger.latest_decision(record.run_id, GATE_COST)
    if latest is None or latest.choice != CHOICE_PROCEED:
        return None
    return latest


def claim_approval(
    ledger: Ledger, state_dir: Path, fingerprint: Fingerprint, causes: tuple[str, ...]
) -> Approval | None:
    """Take the Principal's approval for this dispatch, if there is one.

    Looks through the open records of held dispatches for one that is this
    same dispatch and whose last recorded choice is to let it proceed. Taking
    it moves the record out of the open ones, which only one caller can do,
    so one approval starts one dispatch. `causes` are the grounds the gate
    holds the dispatch on now: an approval covers the grounds the Principal
    was shown, and not one that has arisen since. Any doubt means no
    approval: an unreadable record, a changed prompt, parameter or Manifest,
    another session, a further ground.
    """
    folder = Path(state_dir) / "blocks"
    pattern = f"{glob.escape(fingerprint.session_id)}-*.json"
    for record in _records_in(folder, OPEN, pattern):
        if not fingerprint.matches(record.data):
            continue
        if not _grounds_were_shown(record.data, causes):
            continue
        latest = _approved(ledger, record)
        if latest is None:
            continue
        if ledger.run_exists(record.run_id):
            continue
        used = folder / "used"
        try:
            used.mkdir(parents=True, exist_ok=True)
            os.replace(record.path, used / record.path.name)
        except OSError:
            # Another dispatch took this approval first, or the record cannot
            # be moved. Either way it is not ours.
            continue
        return Approval(
            run_id=record.run_id,
            decision_id=latest.decision_id,
            reason=record.data.get("reason"),
            task_id=record.data.get("task_id"),
        )
    return None


def approvals_that_do_not_cover(
    ledger: Ledger, state_dir: Path, fingerprint: Fingerprint, causes: tuple[str, ...]
) -> list[str]:
    """Why an approval recorded for this work does not let this dispatch through.

    For the surface of a dispatch the gate holds. Someone who approved a
    dispatch and then sees it held again should be told that the approval is
    there, and what keeps it from applying. Only approvals for the same work
    are named: the same session sending the same Role the same Manifest.
    """
    notes: list[str] = []
    folder = Path(state_dir) / "blocks"
    pattern = f"{glob.escape(fingerprint.session_id)}-*.json"
    for record in _records_in(folder, OPEN, pattern):
        if not fingerprint.same_work(record.data) or _approved(ledger, record) is None:
            continue
        changed = fingerprint.differences(record.data)
        if changed:
            why = f"{_and(changed)} changed after it was held"
        elif not _grounds_were_shown(record.data, causes):
            why = "the gate now has a ground to hold it that it did not have then"
        else:
            continue
        notes.append(
            f"An approval is recorded for `{record.run_id}`. It does not cover this dispatch: {why}."
        )
    return notes[-2:]


def _and(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# --- Recording a choice ----------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _writer_version() -> str:
    from metaensemble import __version__

    return str(__version__)


def _choice_for(gate: str, option_id: int) -> str:
    choice = DECISION_CHOICES[gate].get(option_id)
    if choice is None:
        raise DecisionError(f"the {gate} gate offers options 1 to 4, not {option_id!r}")
    return choice


def _id_start(run_ref: str) -> str:
    ref = (run_ref or "").strip()
    if len(ref) < MIN_ID_PREFIX:
        raise DecisionError(
            f"give the id the gate showed, or at least its first {MIN_ID_PREFIX} characters"
        )
    return ref


def _one(matches: list[str], ref: str, what: str) -> str:
    distinct = sorted(set(matches))
    if not distinct:
        raise DecisionError(f"no {what} has an id starting with `{ref}` in this project")
    if len(distinct) > 1:
        shown = ", ".join(f"`{m}`" for m in distinct[:4])
        raise DecisionError(f"`{ref}` is the start of more than one id ({shown}): give more of it")
    return distinct[0]


def record_cost_decision(
    ledger: Ledger, state_dir: Path, run_ref: str, option_id: int, note: str | None = None
) -> tuple[Decision, str]:
    """Record what the Principal chose for a dispatch the cost gate held or flagged.

    Returns the Decision and a sentence saying what happens next.
    """
    choice = _choice_for(GATE_COST, option_id)
    run_ref = _id_start(run_ref)
    records = [r for r in gate_records(state_dir) if r.run_id.startswith(run_ref)]
    run_id = _one([r.run_id for r in records], run_ref, "dispatch held or flagged by the cost gate")
    # One dispatch has one record. If a record was copied by hand, the one
    # that is furthest along says where the dispatch is.
    rank = {USED: 0, OPEN: 1, NOTIFY: 2}
    record = sorted((r for r in records if r.run_id == run_id), key=lambda r: rank[r.status])[0]

    if choice == CHOICE_PROCEED and record.status == USED:
        raise DecisionError(
            f"dispatch `{run_id}` has already proceeded on an approval; "
            "a dispatch the gate holds again gets a new id"
        )
    latest = ledger.latest_decision(run_id, GATE_COST)
    if choice == CHOICE_PROCEED and record.status == OPEN and latest is not None and latest.choice == CHOICE_PROCEED:
        raise DecisionError(
            f"dispatch `{run_id}` is already approved; send it again unchanged and it proceeds once"
        )

    data = record.data
    decision = Decision(
        decision_id=str(uuid7()),
        decided_ts=_now(),
        gate=GATE_COST,
        run_id=run_id,
        option_id=option_id,
        choice=choice,
        gate_state=record.gate_state,
        gate_reason=data.get("reason"),
        overrode_gate=int(decision_overrides(GATE_COST, choice, record.gate_state)),
        session_id=data.get("session_id"),
        task_id=data.get("task_id"),
        manifest_id=data.get("manifest_id"),
        role_id=data.get("role_id"),
        note=(note or None),
        writer_version=_writer_version(),
    )
    ledger.append_decision(decision)

    if record.status == OPEN and choice == CHOICE_PROCEED:
        follow = (
            "Send the same dispatch again, unchanged and in the same session: it proceeds once. "
            "A changed prompt, parameter or Manifest is a different dispatch and is judged afresh."
        )
    elif record.status == OPEN:
        follow = "The dispatch stays held. Nothing was started."
    elif record.status == NOTIFY:
        follow = "The gate had only flagged this dispatch, so it had already started."
    else:
        follow = "This dispatch had already proceeded on an earlier approval."
    return decision, follow


def _flagged_axes(findings_json: str | None) -> str | None:
    """What made the quality gate flag a Deliverable: each flagged axis and what it found.

    The first finding of an axis is given and the rest are counted, the way the
    gate's own summary gives them. The Run keeps them all.
    """
    try:
        loaded = json.loads(findings_json or "{}")
    except ValueError:
        return None
    axes = loaded.get("axes") if isinstance(loaded, dict) else None
    pieces = []
    for a in axes if isinstance(axes, list) else []:
        if not isinstance(a, dict) or a.get("state") not in DECISION_GATE_STATES:
            continue
        found = a.get("findings") if isinstance(a.get("findings"), list) else []
        found = [str(f) for f in found if str(f).strip()]
        if found:
            more = f" (+{len(found) - 1} more)" if len(found) > 1 else ""
            pieces.append(f"{a.get('name')}: {found[0]}{more}")
        else:
            pieces.append(f"{a.get('name')}: {a.get('state')}")
    return "; ".join(pieces) or None


def record_quality_decision(
    ledger: Ledger, run_ref: str, option_id: int, note: str | None = None
) -> tuple[Decision, str]:
    """Record what the Principal chose for a Deliverable the quality gate flagged."""
    choice = _choice_for(GATE_QUALITY, option_id)
    run_ref = _id_start(run_ref)
    run_id = _one(ledger.find_run_ids(run_ref), run_ref, "recorded Run")
    run = ledger.get_run(run_id)
    if run is None:  # the id was just listed; only a concurrent restore could do this
        raise DecisionError(f"Run `{run_id}` is no longer in the Ledger")
    if run.quality_state not in DECISION_GATE_STATES:
        said = f"its check ended as `{run.quality_state}`" if run.quality_state else "the check did not run on it"
        raise DecisionError(
            f"the quality gate did not flag Run `{run_id}` ({said}), so it asked for no decision"
        )
    executor = ledger.get_executor(run.executor_id)
    decision = Decision(
        decision_id=str(uuid7()),
        decided_ts=_now(),
        gate=GATE_QUALITY,
        run_id=run_id,
        option_id=option_id,
        choice=choice,
        gate_state=run.quality_state,
        gate_reason=_flagged_axes(run.quality_findings_json),
        overrode_gate=int(decision_overrides(GATE_QUALITY, choice, run.quality_state)),
        session_id=run.session_id,
        task_id=run.task_id,
        manifest_id=None,
        role_id=executor.role_id if executor else None,
        note=(note or None),
        writer_version=_writer_version(),
    )
    ledger.append_decision(decision)
    if decision.overrode_gate:
        follow = "The Deliverable stands as it is. The Ledger shows it was accepted over the gate's findings."
    else:
        follow = "The Deliverable is not accepted yet. Nothing was dispatched by recording this."
    return decision, follow


# --- What a person is shown ------------------------------------------------------


def describe(decision: Decision) -> str:
    """One Decision in a few words: the option number and what it means."""
    words = CHOICE_WORDS.get(decision.gate, {}).get(decision.choice, decision.choice)
    return f"{decision.option_id}: {words}"


def quality_surface(run_id: str, summary: str, options: tuple[dict, ...] | list[dict]) -> str:
    """The quality gate's finding, its four options, and how a choice is recorded."""
    lines = [f"## MetaEnsemble quality gate — Run {run_id}", summary, "", "Options:"]
    for opt in options:
        lines.append(f"  {opt['id']}. {opt['label']}")
    lines.extend(["", f"The Principal's choice is recorded with: {record_command(run_id, GATE_QUALITY)}"])
    return "\n".join(lines)


def format_decisions(decisions: list[Decision]) -> str:
    """A table of Decisions, newest first, for `ledger decisions`."""
    if not decisions:
        return "(no decisions recorded)"
    lines = [
        "| When (UTC) | Gate | Run | The gate said | The Principal chose | Note |",
        "|---|---|---|---|---|---|",
    ]
    for d in decisions:
        said = f"{d.gate_state}: {d.gate_reason}" if d.gate_reason else d.gate_state
        chose = describe(d) + (" (over the gate)" if d.overrode_gate else "")
        cells = (
            d.decided_ts[:16].replace("T", " "),
            d.gate,
            f"`{d.run_id}`",
            said,
            chose,
            d.note or "",
        )
        lines.append("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in cells) + " |")
    lines.extend([
        "",
        "A row is written when a choice is entered with `metaensemble decide`. "
        "The record cannot show who entered it.",
    ])
    return "\n".join(lines)
