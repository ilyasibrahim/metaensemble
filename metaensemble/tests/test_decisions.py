"""What the Principal decides at a gate is recorded, and an approval takes effect.

The cost gate holds a dispatch and shows four options; the first lets it
proceed. The quality gate flags a Deliverable and shows four options; the
first accepts it as it is. Before 0.4.0 nothing recorded either choice, and a
dispatch the cost gate held was held again every time it was sent.

Every test drives the real hook entry points as subprocesses, the way the
installed launcher does, and reads the Ledger afterwards.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from metaensemble.lib.decisions import (
    DecisionError,
    Fingerprint,
    claim_approval,
    file_sha256,
    gate_records,
    params_fingerprint,
    quality_surface,
    record_cost_decision,
    record_quality_decision,
)
from metaensemble.lib.ids import uuid7
from metaensemble.lib.ledger import (
    DECISION_CHOICES,
    GATE_COST,
    GATE_QUALITY,
    Decision,
    Ledger,
    canonical_migration_sql,
    schema_gaps,
)
from metaensemble.lib.transcript import prompt_fingerprint
from metaensemble.tests.test_fit_to_adopt import (
    _adopt_on,
    adopted_project,
    completed,
    launched,
    pending,
    post,
    pre,
    run_hook,
    running,
    runs,
    stop,
    subagent_stop,
    write_event,
)

ROOT = Path(__file__).resolve().parents[2]

# 160,000 characters is about 40,000 tokens: over the hard limit of 40% of the
# default window (88,000 tokens), so the cost gate holds the dispatch.
OUTSIZED = "x" * 160_000
# 100,000 characters is about 25,000 tokens: between the soft and hard limits,
# so the gate flags the dispatch and lets it start.
MIDDLING = "y" * 100_000


def state(project: Path) -> Path:
    return project / ".metaensemble" / "state"


def open_ledger(project: Path) -> Ledger:
    ledger = Ledger(db_path=state(project) / "department.db")
    ledger.initialize(canonical_migration_sql())
    return ledger


def decisions(project: Path) -> list[dict]:
    con = sqlite3.connect(state(project) / "department.db")
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM decisions ORDER BY decided_ts, decision_id")]
    finally:
        con.close()


def held(out: dict) -> bool:
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def open_records(project: Path) -> list[dict]:
    return [r.data for r in gate_records(state(project)) if r.status == "open"]


def decide(project: Path, run_ref: str, option: int, gate: str = GATE_COST, note: str | None = None):
    ledger = open_ledger(project)
    try:
        if gate == GATE_COST:
            return record_cost_decision(ledger, state(project), run_ref, option, note)
        return record_quality_decision(ledger, run_ref, option, note)
    finally:
        ledger.close()


def cli(project: Path, home: Path, *args: str):
    """Run a command of the tool from the project, as a person or the Coordinator would."""
    _adopt_on(home)
    env = {**os.environ, "HOME": str(home), "PYTHONPATH": str(ROOT)}
    for key in ("METAENSEMBLE_STATE_DIR", "CLAUDE_PROJECT_DIR"):
        env.pop(key, None)
    cp = subprocess.run([sys.executable, "-m", "metaensemble.cli", *args],
                        capture_output=True, text=True, cwd=str(project), env=env, timeout=120)
    return cp.returncode, cp.stdout, cp.stderr


def hold(project: Path, home: Path, *, session: str = "s1", prompt: str = OUTSIZED, role: str = "backend") -> str:
    """Send a dispatch the gate holds. Returns the id the gate gave it."""
    before = {r["run_id"] for r in open_records(project)}
    _rc, out, _ = pre(project, home, session=session, tool_use_id="held", prompt=prompt, role=role)
    assert held(out), f"the gate did not hold the dispatch: {out}"
    new = [r["run_id"] for r in open_records(project) if r["run_id"] not in before]
    assert len(new) == 1, "a held dispatch leaves one record"
    return new[0]


# --- The cost gate: a held dispatch ------------------------------------------


def test_a_held_dispatch_names_its_run_and_how_to_record_the_choice(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1", prompt=OUTSIZED)
    assert held(out)
    surface = out["hookSpecificOutput"]["permissionDecisionReason"]
    [record] = open_records(project)

    assert "1. Approve and proceed at current tier" in surface
    assert f"decide {record['run_id']} --gate cost --option <1-4>" in surface, \
        "the surface does not say how the choice is recorded"
    assert "sent again unchanged, proceeds once" in surface
    assert record["state"] == "block" and record["role_id"] == "backend"
    assert record["causes"] == ["run_size"], "the record does not say on what ground the dispatch is held"
    assert record["prompt_sha256"] == prompt_fingerprint(OUTSIZED)
    assert pending(project) == [] and runs(project) == [], "a held dispatch must not look started"


def test_a_held_dispatch_sent_again_without_a_decision_stays_held(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    first = hold(project, isolated_home)
    second = hold(project, isolated_home)
    assert first != second, "each held attempt is its own dispatch"
    assert pending(project) == [] and decisions(project) == []


def test_option_one_lets_the_same_dispatch_proceed_once(tmp_path, isolated_home):
    """Defect: the gate offered `Approve and proceed`, and no approval could take effect."""
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)

    decision, follow = decide(project, run_id, 1, note="needed today")
    assert decision.choice == "proceed" and decision.overrode_gate == 1
    assert "proceeds once" in follow

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    assert not held(out) and out.get("continue") is True, f"the approved dispatch was held again: {out}"
    assert "proceeding on a recorded approval" in out["systemMessage"]
    assert decision.decision_id in out["systemMessage"], "the Principal is not told which decision let it through"
    assert [p.stem for p in pending(project)] == [run_id], "the dispatch did not start under the id it was given"
    assert open_records(project) == [], "the record of a dispatch that proceeded is still open"

    # One approval, one dispatch: the same thing sent a third time is held.
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t3", prompt=OUTSIZED)
    assert held(out), "one approval let a second dispatch through"
    assert len(pending(project)) == 1

    [row] = decisions(project)
    assert (row["gate"], row["option_id"], row["choice"], row["gate_state"]) == ("cost", 1, "proceed", "block")
    assert row["overrode_gate"] == 1 and row["note"] == "needed today"
    assert "hard limit" in row["gate_reason"], "the record does not say what the gate had said"
    assert row["session_id"] == "s1" and row["role_id"] == "backend"


def test_the_run_that_proceeds_carries_the_id_the_decision_names(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    post(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED,
         response=completed("a1", "Done."))

    [row] = runs(project)
    [decision] = decisions(project)
    assert row["run_id"] == run_id == decision["run_id"], "the Decision and the Run it let through do not meet"
    assert row["task_id"] == decision["task_id"], "they name different Tasks"
    assert row["tool_use_id"] == "t2"


@pytest.mark.parametrize("change", ["prompt", "role", "session"])
def test_an_approval_covers_only_the_dispatch_it_was_given_for(tmp_path, isolated_home, change):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)

    sent = {"session": "s1", "prompt": OUTSIZED, "role": "backend"}
    sent[change] = {"prompt": OUTSIZED + " and one thing more", "role": "frontend", "session": "s2"}[change]
    _rc, out, _ = pre(project, isolated_home, tool_use_id="t2", **sent)
    assert held(out), f"an approval let through a dispatch with another {change}"
    assert pending(project) == []
    # Someone who approved a dispatch and sees it held again is told why the approval does not
    # apply. Another Role's or another session's dispatch is other work, and nothing is said.
    surface = out["hookSpecificOutput"]["permissionDecisionReason"]
    if change == "prompt":
        assert (f"Note: An approval is recorded for `{run_id}`. It does not cover this dispatch: "
                "its prompt changed after it was held.") in surface
    else:
        assert "An approval is recorded" not in surface

    # The dispatch it was given for still proceeds.
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t3", prompt=OUTSIZED)
    assert not held(out)


def _manifest(project: Path, budget: int) -> tuple[str, Path]:
    manifest_id = f"hm-{uuid7()}"
    path = project / ".metaensemble" / "manifests" / f"{manifest_id}.yaml"
    path.write_text(textwrap.dedent(f"""\
        manifest_id: {manifest_id}
        version: 1
        task: "large-refactor"
        context:
          files:
            - path: mod.py
        expected_deliverables:
          - path: mod.py
        constraints:
          model_tier: sonnet
          window_budget: {budget}
        acceptance:
          - the module still imports
        """))
    return manifest_id, path


def test_an_approval_does_not_cover_a_manifest_changed_after_the_hold(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    manifest_id, path = _manifest(project, 40_000)
    prompt = f"[manifest: {manifest_id}] Refactor the module."
    run_id = hold(project, isolated_home, prompt=prompt)
    [record] = open_records(project)
    assert record["manifest_id"] == manifest_id and record["manifest_sha256"] == file_sha256(path)
    decide(project, run_id, 1)

    path.write_text(path.read_text().replace("window_budget: 40000", "window_budget: 80000"))
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=prompt)
    assert held(out), "an approval for one Manifest let a larger one through"
    assert "its Manifest file changed after it was held" in out["hookSpecificOutput"]["permissionDecisionReason"]

    path.write_text(path.read_text().replace("window_budget: 80000", "window_budget: 40000"))
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t3", prompt=prompt)
    assert not held(out), "the dispatch as approved did not proceed"
    [decision] = decisions(project)
    assert decision["manifest_id"] == manifest_id


def test_the_last_choice_recorded_is_the_one_in_force(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    decide(project, run_id, 4, note="on reflection, revise it")

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    assert held(out), "a withdrawn approval still let the dispatch through"
    assert [d["choice"] for d in decisions(project)] == ["proceed", "revise"], "the first choice must stay on record"


@pytest.mark.parametrize("option, choice", [(2, "drop_tier"), (3, "split"), (4, "revise")])
def test_the_other_options_are_recorded_and_start_nothing(tmp_path, isolated_home, option, choice):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decision, follow = decide(project, run_id, option)
    assert decision.choice == choice and decision.overrode_gate == 0
    assert "stays held" in follow

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    assert held(out) and pending(project) == []


def test_a_dispatch_cannot_be_approved_twice_or_after_it_proceeded(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    with pytest.raises(DecisionError, match="already approved"):
        decide(project, run_id, 1)

    pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    with pytest.raises(DecisionError, match="already proceeded"):
        decide(project, run_id, 1)
    assert len(decisions(project)) == 1


def test_one_approval_is_taken_by_one_caller(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    fingerprint = Fingerprint(session_id="s1", role_id="backend", prompt_sha256=prompt_fingerprint(OUTSIZED),
                              params_sha256=params_fingerprint({}))

    ledger = open_ledger(project)
    try:
        assert claim_approval(ledger, state(project), fingerprint, ("run_size", "window")) is None, \
            "an approval covered a ground the Principal was not shown"
        first = claim_approval(ledger, state(project), fingerprint, ("run_size",))
        second = claim_approval(ledger, state(project), fingerprint, ("run_size",))
    finally:
        ledger.close()
    assert first is not None and first.run_id == run_id
    assert second is None, "the same approval was handed out twice"


def test_a_caller_that_loses_the_race_for_an_approval_is_given_none(tmp_path, isolated_home, monkeypatch):
    """Two dispatches reach the gate at the same moment and both find the approved record.

    Only one of them can move it. The other finds it gone when its own move
    fails, and must not start on the approval the first one took.
    """
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    fingerprint = Fingerprint(session_id="s1", role_id="backend", prompt_sha256=prompt_fingerprint(OUTSIZED),
                              params_sha256=params_fingerprint({}))
    move = os.replace
    moved_by_the_other: list[str] = []

    def the_other_caller_moves_it_first(source, target):
        move(source, target)
        moved_by_the_other.append(Path(target).name)
        return move(source, target)

    monkeypatch.setattr("metaensemble.lib.decisions.os.replace", the_other_caller_moves_it_first)
    ledger = open_ledger(project)
    try:
        late = claim_approval(ledger, state(project), fingerprint, ("run_size",))
    finally:
        ledger.close()
    assert len(moved_by_the_other) == 1, "the approved record was not found, so the race was not played out"
    assert late is None, "a caller whose move failed was still given the approval"
    assert open_records(project) == []


def test_a_record_that_cannot_be_read_approves_nothing(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)
    [path] = (state(project) / "blocks").glob("*.json")
    path.write_text("{ not json")

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    assert held(out), "a dispatch proceeded on a record that could not be read"


def test_an_id_that_names_nothing_or_too_much_is_refused(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    first = hold(project, isolated_home)
    second = hold(project, isolated_home, prompt=OUTSIZED + "!")
    with pytest.raises(DecisionError, match="no dispatch held or flagged"):
        decide(project, "ffffffff", 1)
    shared = os.path.commonprefix([first, second])
    with pytest.raises(DecisionError, match="more than one id"):
        decide(project, shared, 1)
    assert decisions(project) == []


def test_an_id_must_be_given_by_enough_of_itself(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    for too_short in ("", "0", run_id[:7]):
        with pytest.raises(DecisionError, match="at least its first 8 characters"):
            decide(project, too_short, 1)
    assert decisions(project) == []
    decision, _follow = decide(project, run_id[:8], 1)
    assert decision.run_id == run_id


def test_another_model_or_mode_makes_it_a_different_dispatch(tmp_path, isolated_home):
    """`Approve and proceed at current tier` is not an approval at another tier."""
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    decide(project, run_id, 1)

    def send(tool_use_id: str, **changed):
        return run_hook("pre_task.py", {
            "hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": "s1",
            "tool_use_id": tool_use_id,
            "tool_input": {"subagent_type": "backend", "prompt": OUTSIZED, "description": "work", **changed},
        }, cwd=project, home=isolated_home)

    _rc, out, _ = send("t2", model="opus")
    assert held(out), "an approval at one model tier let the dispatch through at another"
    assert "its parameters changed after it was held" in out["hookSpecificOutput"]["permissionDecisionReason"]

    # The description is a label. Another one does not make another dispatch.
    _rc, out, _ = send("t3", description="work, as approved")
    assert not held(out)
    assert [p.stem for p in pending(project)] == [run_id]


# --- The cost gate: unprecedented and irreversible work ------------------------


def _small_manifest(project: Path, task: str, *, irreversible: bool | None = None,
                    manifest_id: str | None = None) -> str:
    manifest_id = manifest_id or f"hm-{uuid7()}"
    extra = "" if irreversible is None else f"\n  irreversible: {str(irreversible).lower()}"
    (project / ".metaensemble" / "manifests" / f"{manifest_id}.yaml").write_text(
        f"manifest_id: {manifest_id}\nversion: 1\ntask: \"{task}\"\n"
        "context:\n  files:\n    - path: mod.py\n"
        "expected_deliverables:\n  - path: notes.md\n"
        f"constraints:\n  model_tier: sonnet\n  window_budget: 4000{extra}\n"
        "acceptance:\n  - the notes say what changed\n")
    return manifest_id


def test_a_pattern_becomes_familiar_by_running(tmp_path, isolated_home):
    """Defect: a new Manifest pattern was held, the hint said `Pick option 1 to approve`, and
    nothing could approve it. It never ran, so it never stopped being new."""
    project = adopted_project(tmp_path)
    prompt = f"[manifest: {_small_manifest(project, 'write-notes')}] Write the notes."

    seen = []
    for attempt in range(1, 5):
        tool_use_id = f"t{attempt}"
        _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id=tool_use_id, prompt=prompt)
        if held(out):
            surface = out["hookSpecificOutput"]["permissionDecisionReason"]
            assert "novel Manifest pattern" in surface and "Hint: this Role has not yet finished" in surface
            seen.append("held")
            decide(project, open_records(project)[-1]["run_id"], 1)
            _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id=tool_use_id, prompt=prompt)
            assert not held(out), f"attempt {attempt}: the approved dispatch did not start"
        elif "systemMessage" in out:
            assert "still new" in out["systemMessage"]
            seen.append("flagged")
        else:
            seen.append("quiet")
        post(project, isolated_home, session="s1", tool_use_id=tool_use_id, prompt=prompt,
             response=completed(f"a{attempt}", "Done."))

    assert seen == ["held", "held", "flagged", "quiet"]
    assert [r["outcome"] for r in runs(project)] == ["ok"] * 4
    assert [d["choice"] for d in decisions(project)] == ["proceed", "proceed"]


def test_an_approval_covers_the_grounds_the_principal_was_shown(tmp_path, isolated_home):
    """The Principal can let a held dispatch proceed, so its reason names every ground that holds
    it, and an approval does not reach a ground that arose after it was given."""
    project = adopted_project(tmp_path)
    prompt = f"[manifest: {_small_manifest(project, 'write-notes')}] Write the notes."
    first = hold(project, isolated_home, prompt=prompt)
    [record] = open_records(project)
    assert record["causes"] == ["novel"]
    decide(project, first, 1)

    # The same dispatch. The project's limits were tightened since, and it is now too large as well.
    (project / ".metaensemble" / "budgets.yaml").write_text(
        "thresholds:\n  run_soft_pct_of_capacity: 1\n  run_hard_pct_of_capacity: 3\n")
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=prompt)
    assert held(out), "an approval given on one ground let the dispatch through on another"
    surface = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert ("Reason: novel Manifest pattern; first occurrence blocks for Principal review; "
            "also this dispatch is 4.5% of window capacity (hard limit 3%)") in surface
    assert (f"Note: An approval is recorded for `{first}`. It does not cover this dispatch: "
            "the gate now has a ground to hold it that it did not have then.") in surface
    [second] = [r for r in open_records(project) if r["run_id"] != first]
    assert second["causes"] == ["novel", "run_size"]

    decide(project, second["run_id"], 1)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t3", prompt=prompt)
    assert not held(out)
    assert [p.stem for p in pending(project)] == [second["run_id"]]


def test_a_run_that_did_not_end_well_does_not_make_a_pattern_familiar(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    prompt = f"[manifest: {_small_manifest(project, 'write-notes')}] Write the notes."
    for attempt in (1, 2, 3):
        run_id = hold(project, isolated_home, prompt=prompt)
        decide(project, run_id, 1)
        pre(project, isolated_home, session="s1", tool_use_id=f"t{attempt}", prompt=prompt)
        post(project, isolated_home, session="s1", tool_use_id=f"t{attempt}", prompt=prompt,
             response=completed(f"a{attempt}", "The build is broken.", is_error=True))
    assert all(r["outcome"] != "ok" for r in runs(project)), [r["outcome"] for r in runs(project)]
    hold(project, isolated_home, prompt=prompt)      # still held after three Runs that did not succeed


def test_work_a_manifest_declares_irreversible_is_held_however_small(tmp_path, isolated_home):
    """Defect: nothing the gate could see was ever classed as irreversible."""
    project = adopted_project(tmp_path)
    (project / ".metaensemble" / "budgets.yaml").write_text(
        "novelty:\n  treat_first_run_of_pattern_as_block: false\n")
    prompt = f"[manifest: {_small_manifest(project, 'tag-release', irreversible=True)}] Tag and publish."

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1", prompt=prompt)
    assert held(out)
    surface = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "action is irreversible (its Manifest declares the work irreversible)" in surface
    assert "mandatory peer review and Principal approval" in surface

    decide(project, open_records(project)[-1]["run_id"], 1)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=prompt)
    assert not held(out), "the Principal's approval did not let irreversible work proceed"

    # The same work without the declaration is small, familiar enough, and proceeds.
    plain = f"[manifest: {_small_manifest(project, 'tag-release', irreversible=False)}] Tag and publish."
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t3", prompt=plain)
    assert not held(out)


def test_a_dispatch_that_asks_for_a_force_push_is_held_by_default(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1",
                      prompt="Rebase the branch, then git push --force origin main.")
    assert held(out)
    assert "action is irreversible (the dispatch mentions `git push`)" in \
        out["hookSpecificOutput"]["permissionDecisionReason"]

    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2",
                      prompt="Rebase the branch and report what conflicts you hit.")
    assert not held(out) and out == {"continue": True}


def test_a_dispatch_that_names_a_manifest_the_gate_cannot_find_does_not_start(tmp_path, isolated_home):
    """Defect: a dispatch naming a Manifest whose file was not there ran as if it named none. Its
    budget, its `irreversible` declaration and its pattern went unread, and only the hook's
    error log said so."""
    project = adopted_project(tmp_path)
    missing = f"hm-{uuid7()}"
    prompt = f"[manifest: {missing}] Deploy the release."
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1", prompt=prompt)
    assert held(out), "a dispatch whose Manifest cannot be read was started"
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert f"Manifest `{missing}`" in reason and "was not found" in reason
    assert ".metaensemble/manifests" in reason, "the reason does not say where the Manifest belongs"
    assert pending(project) == [] and runs(project) == []
    assert open_records(project) == [], "a Manifest that is not there is not a matter of the Principal's choice"

    # Once the Manifest is where the gate looks, the same dispatch is judged by it.
    _small_manifest(project, "deploy-release", irreversible=True, manifest_id=missing)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1", prompt=prompt)
    assert held(out)
    assert "its Manifest declares the work irreversible" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert len(open_records(project)) == 1, "a dispatch held for the Principal leaves its record"


def test_a_manifest_must_spell_the_declaration_as_true_or_false(tmp_path):
    from jsonschema.exceptions import ValidationError

    from metaensemble.lib.manifest import load_manifest

    project = adopted_project(tmp_path)
    manifest_id = _small_manifest(project, "tag-release", irreversible=True)
    path = project / ".metaensemble" / "manifests" / f"{manifest_id}.yaml"
    assert load_manifest(path)["constraints"]["irreversible"] is True
    path.write_text(path.read_text().replace("irreversible: true", "irreversible: maybe"))
    with pytest.raises(ValidationError):
        load_manifest(path)


# --- The cost gate: a flagged dispatch ----------------------------------------


def test_a_flagged_dispatch_starts_and_a_choice_about_it_can_be_recorded(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    _rc, out, _ = pre(project, isolated_home, session="s1", tool_use_id="t1", prompt=MIDDLING)
    assert out.get("continue") is True and not held(out)
    [started] = pending(project)
    surface = out["systemMessage"]
    assert f"decide {started.stem} --gate cost --option <1-4>" in surface
    assert surface in out["hookSpecificOutput"]["additionalContext"], \
        "the Coordinator is not told what the Principal was shown"

    decision, follow = decide(project, started.stem, 3)
    assert (decision.gate_state, decision.choice, decision.overrode_gate) == ("notify", "split", 0)
    assert "already started" in follow
    # Letting a flagged dispatch proceed is the default. It overrides nothing.
    assert decide(project, started.stem, 1)[0].overrode_gate == 0


# --- The quality gate ---------------------------------------------------------


def _flagged_run(tmp_path: Path, home: Path) -> tuple[Path, dict, dict]:
    """A foreground Run whose Deliverable fails the project's own tests."""
    project = adopted_project(tmp_path, "gated")
    (project / "mod.py").write_text("def f():\n    return 1\n")
    (project / "test_mod.py").write_text("def test_f():\n    assert False\n")
    pre(project, home, session="s1", tool_use_id="t1")
    write_event(project, home, session="s1", path=project / "mod.py", agent_id="a1")
    _rc, out, _ = post(project, home, session="s1", tool_use_id="t1", response=completed("a1", "Done."))
    [row] = runs(project)
    return project, row, out


def test_a_flagged_deliverable_shows_its_options_to_the_principal_and_the_coordinator(tmp_path, isolated_home):
    """Defect: the Principal was shown one line with no options, and the Coordinator nothing."""
    _project, row, out = _flagged_run(tmp_path, isolated_home)
    assert row["quality_state"] in ("notify", "block"), f"the gate did not flag the Run: {row['quality_findings_json']}"

    shown = out["systemMessage"]
    assert f"quality gate — Run {row['run_id']}" in shown
    assert "correctness" in shown
    for line in ("1. Accept the Deliverable as-is", "2. Send to peer review", "3. Re-dispatch", "4. Split"):
        assert line in shown, f"the Principal is not shown option `{line}`"
    assert f"decide {row['run_id']} --gate quality --option <1-4>" in shown
    specific = out["hookSpecificOutput"]
    assert specific["hookEventName"] == "PostToolUse"
    assert shown in specific["additionalContext"], "the Coordinator is not told what the Principal was shown"


def test_accepting_a_flagged_deliverable_is_recorded_as_overriding_the_gate(tmp_path, isolated_home):
    """Defect: option 1 read `log the override in the Ledger`, and nothing logged it."""
    project, row, _out = _flagged_run(tmp_path, isolated_home)
    decision, follow = decide(project, row["run_id"], 1, gate=GATE_QUALITY, note="known flaky test")
    assert (decision.choice, decision.overrode_gate, decision.gate_state) == ("accept", 1, row["quality_state"])
    assert "accepted over the gate's findings" in follow

    [recorded] = decisions(project)
    assert recorded["run_id"] == row["run_id"] and recorded["gate"] == "quality"
    assert "correctness" in recorded["gate_reason"], "the record does not say what the gate had found"
    assert "1 test failure(s)" in recorded["gate_reason"], \
        f"the record names the axis and not what it found: {recorded['gate_reason']!r}"
    assert recorded["role_id"] == "backend" and recorded["note"] == "known flaky test"
    assert runs(project)[0] == row, "recording a decision must not change the Run"

    # The other options are choices too, and none of them overrides the gate.
    later, follow = decide(project, row["run_id"], 2, gate=GATE_QUALITY)
    assert (later.choice, later.overrode_gate) == ("peer_review", 0)
    assert "not accepted yet" in follow


def test_a_background_runs_verdict_reaches_the_principal_with_its_options_when_the_turn_ends(tmp_path, isolated_home):
    """Defect: a Run that ran in the background is recorded when its turn ends, and its verdict
    was one line of that turn's summary, with no options and no way to answer it."""
    project = adopted_project(tmp_path, "gated")
    (project / "mod.py").write_text("def f():\n    return 1\n")
    (project / "test_mod.py").write_text("def test_f():\n    assert False\n")
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    post(project, isolated_home, session="s1", tool_use_id="t1", response=launched("a1"))
    write_event(project, isolated_home, session="s1", path=project / "mod.py", agent_id="a1")
    subagent_stop(project, isolated_home, session="s1", agent_id="a1", last="Done.",
                  background_tasks=[running("a1")])
    _rc, out, _ = stop(project, isolated_home, session="s1", background_tasks=[])

    [row] = runs(project)
    assert row["end_evidence"] == "subagent_stop", "the Run was not recorded at the end of the turn"
    assert row["quality_state"] in ("notify", "block"), f"the gate did not flag the Run: {row['quality_findings_json']}"

    summary = out["systemMessage"]
    assert f"quality gate — Run {row['run_id']}" in summary, "the summary does not name the Run the verdict is on"
    assert "1 test failure(s)" in summary
    for line in ("1. Accept the Deliverable as-is", "2. Send to peer review", "3. Re-dispatch", "4. Split"):
        assert line in summary, f"the Principal is not shown option `{line}`"
    assert f"decide {row['run_id']} --gate quality --option <1-4>" in summary

    # The id the summary gives is the one a choice is recorded against.
    decision, _follow = decide(project, row["run_id"], 1, gate=GATE_QUALITY)
    assert (decision.choice, decision.overrode_gate) == ("accept", 1)

    # The verdict is given once. The next turn's summary does not repeat it.
    _rc, later, _ = stop(project, isolated_home, session="s1", background_tasks=[])
    assert "quality gate" not in later["systemMessage"]


def test_a_deliverable_the_gate_did_not_flag_asks_for_no_decision(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    pre(project, isolated_home, session="s1", tool_use_id="t1")
    _rc, out, _ = post(project, isolated_home, session="s1", tool_use_id="t1", response=completed("a1", "Done."))
    [row] = runs(project)
    assert row["quality_state"] is None and "hookSpecificOutput" not in out

    with pytest.raises(DecisionError, match="did not flag"):
        decide(project, row["run_id"], 1, gate=GATE_QUALITY)
    with pytest.raises(DecisionError, match="no recorded Run"):
        decide(project, "ffffffff", 1, gate=GATE_QUALITY)
    assert decisions(project) == []


# --- The Ledger ---------------------------------------------------------------


def _decision(**changes) -> Decision:
    base = dict(decision_id=str(uuid7()), decided_ts="2026-12-15T10:00:00+00:00", gate=GATE_COST,
                run_id=str(uuid7()), option_id=1, choice="proceed", gate_state="block", overrode_gate=1)
    return Decision(**{**base, **changes})


@pytest.mark.parametrize("changes, why", [
    ({"choice": "accept"}, "option"),                 # option 1 of the cost gate is not `accept`
    ({"option_id": 5}, "option"),
    ({"gate": "budget"}, "gate must be"),
    ({"gate_state": "auto"}, "asked for no decision"),
    ({"overrode_gate": 0}, "overrode_gate"),          # letting a held dispatch proceed does override
    ({"gate_state": "notify"}, "overrode_gate"),      # letting a flagged one proceed does not
    ({"run_id": " "}, "run_id"),
])
def test_the_ledger_refuses_a_decision_no_gate_surface_offered(tmp_ledger, changes, why):
    with pytest.raises(ValueError, match=why):
        tmp_ledger.append_decision(_decision(**changes))
    assert tmp_ledger.get_recent_decisions() == []


def test_a_decision_is_written_once(tmp_ledger):
    decision = _decision()
    assert tmp_ledger.append_decision(decision) is True
    assert tmp_ledger.append_decision(_decision(decision_id=decision.decision_id, note="again")) is False
    assert tmp_ledger.get_decisions_for_run(decision.run_id) == [decision]
    assert tmp_ledger.latest_decision(decision.run_id, GATE_COST) == decision
    assert tmp_ledger.latest_decision(decision.run_id, GATE_QUALITY) is None


def test_an_older_ledger_gains_the_decisions_table(tmp_path):
    db = tmp_path / "department.db"
    ledger = Ledger(db_path=db)
    ledger.initialize(canonical_migration_sql())
    ledger._conn.execute("DROP TABLE decisions")  # a Ledger from before the table existed
    assert "table `decisions` is missing" in schema_gaps(ledger._conn)
    ledger.close()

    ledger = Ledger(db_path=db)
    ledger.initialize(canonical_migration_sql())
    try:
        assert schema_gaps(ledger._conn) == []
        assert ledger.append_decision(_decision()) is True
    finally:
        ledger.close()


def test_the_option_numbers_shown_are_the_ones_recorded():
    from metaensemble.hooks.pre_task import _DECISION_OPTIONS
    from metaensemble.lib.quality_gate import QUALITY_OPTIONS

    shown = {GATE_COST: _DECISION_OPTIONS, GATE_QUALITY: QUALITY_OPTIONS}
    words = {
        (GATE_COST, "proceed"): "proceed", (GATE_COST, "drop_tier"): "Drop the model tier",
        (GATE_COST, "split"): "Split", (GATE_COST, "revise"): "revision",
        (GATE_QUALITY, "accept"): "Accept", (GATE_QUALITY, "peer_review"): "peer review",
        (GATE_QUALITY, "redispatch"): "Re-dispatch", (GATE_QUALITY, "split"): "Split",
    }
    for gate, options in shown.items():
        assert [o["id"] for o in options] == sorted(DECISION_CHOICES[gate])
        for option in options:
            choice = DECISION_CHOICES[gate][option["id"]]
            assert words[(gate, choice)] in option["label"], \
                f"option {option['id']} of the {gate} gate is shown as `{option['label']}` and recorded as `{choice}`"


def test_the_user_guide_shows_each_surface_as_the_hook_prints_it(tmp_path):
    """The guide's examples are what a person will see at a gate. Each is built here by the code
    that prints the surface, from the figures the guide uses, and must be in the guide word for word."""
    from metaensemble.hooks.pre_task import _format_decision_surface
    from metaensemble.lib.config import load_budget_config
    from metaensemble.lib.cost_gate import evaluate
    from metaensemble.lib.quality_gate import QUALITY_OPTIONS, GateState, build_decision
    from metaensemble.lib.quality_runners import _ran

    guide = (ROOT / "docs" / "USER-GUIDE.md").read_text(encoding="utf-8")
    defaults = load_budget_config(user_path=tmp_path / "none.yaml", project_path=tmp_path / "none.yaml")
    window = dict(remaining_window_tokens=70_000, used_window_tokens=18_000, window_capacity_tokens=88_000,
                  config=defaults)

    held_first = evaluate(estimated_tokens=8000, is_irreversible=True, is_novel_pattern=True, pattern_runs=0,
                          irreversible_because="its Manifest declares the work irreversible", **window)
    assert _format_decision_surface(held_first, 8000, blocked=True,
                                    run_id="01a2794b-c6f1-7ec2-bc36-bf479d5806a2") in guide, \
        "the guide's example of a held dispatch is not what the cost gate prints"

    flagged = evaluate(estimated_tokens=24_100, is_irreversible=False, is_novel_pattern=False, **window)
    assert _format_decision_surface(flagged, 24_100, blocked=False,
                                    run_id="01a2794b-c47c-71ea-ad58-ce1c8681e9b1") in guide, \
        "the guide's example of a flagged dispatch is not what the cost gate prints"

    verdict = build_decision((
        _ran("correctness", GateState.AUTO, ("14 passed",), 0.0),
        _ran("security", GateState.BLOCK, ("high: subprocess_popen_with_shell_equals_true (login.py:42)",
                                           "medium: hardcoded_password_string (login.py:18)"), 2.0),
        _ran("maintainability", GateState.NOTIFY, ("F401: `os` imported but unused (login.py:3)",
                                                   "E711: comparison to None (login.py:27)",
                                                   "F841: local variable `token` is assigned to but never used "
                                                   "(login.py:31)"), 7.0),
    ))
    assert quality_surface("01a279af-ff92-7660-bb02-a853c7f73a19", verdict.summary, QUALITY_OPTIONS) in guide, \
        "the guide's example of a flagged Deliverable is not what the quality gate prints"


# --- The command ---------------------------------------------------------------


def test_decide_and_ledger_decisions_from_the_command_line(tmp_path, isolated_home):
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)

    rc, out, err = cli(project, isolated_home, "decide", run_id[:20], "--gate", "cost", "--option", "1",
                       "--note", "ship it")
    assert rc == 0, err
    assert f"Recorded for `{run_id}` at the cost gate: option 1: let it proceed." in out
    assert "lets through what the gate had held" in out and "proceeds once" in out

    rc, out, err = cli(project, isolated_home, "decide", run_id, "--gate", "cost", "--option", "1")
    assert rc == 1 and "already approved" in err and out == ""

    rc, out, err = cli(project, isolated_home, "ledger", "decisions")
    assert rc == 0, err
    assert f"`{run_id}`" in out and "1: let it proceed (over the gate)" in out and "ship it" in out
    assert "cannot show who entered it" in out

    rc, out, err = cli(project, isolated_home, "standup")
    assert rc == 0, err
    assert "Decisions recorded: 1 (1 let through what a gate had held or flagged)" in out

    _rc, hook_out, _ = pre(project, isolated_home, session="s1", tool_use_id="t2", prompt=OUTSIZED)
    assert not held(hook_out)


def test_decide_outside_a_project_records_nothing(tmp_path, isolated_home):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    rc, out, err = cli(elsewhere, isolated_home, "decide", "0190", "--gate", "cost", "--option", "1")
    assert rc != 0 and "adopt" in (out + err)
    assert not (elsewhere / ".metaensemble").exists()


def test_the_record_of_a_held_dispatch_is_plain_json(tmp_path, isolated_home):
    """The Coordinator may read the record when the denial text was lost."""
    project = adopted_project(tmp_path)
    run_id = hold(project, isolated_home)
    [path] = (state(project) / "blocks").glob("s1-*.json")
    record = json.loads(path.read_text())
    assert record["run_id"] == run_id and record["default"] == "paused" and len(record["options"]) == 4
