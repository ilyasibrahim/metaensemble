"""Tests for the two-axis cost gate (metaensemble/lib/cost_gate.py)."""
from __future__ import annotations

from metaensemble.lib.config import BudgetConfig, load_budget_config
from metaensemble.lib.cost_gate import (
    GateState,
    dispatch_irreversibility,
    evaluate,
    is_action_irreversible,
)


def _config(
    *,
    run_soft: float = 5.0,
    run_hard: float = 15.0,
    window_warn: float = 30.0,
    window_block: float = 10.0,
    capacity: int = 88_000,
) -> BudgetConfig:
    """Build a BudgetConfig with the capacity-relative defaults."""
    return BudgetConfig(
        run_soft_pct_of_capacity=run_soft,
        run_hard_pct_of_capacity=run_hard,
        window_warn_pct_remaining=window_warn,
        window_block_pct_remaining=window_block,
        window_capacity_tokens=capacity,
        irreversible_actions=[
            "Write to existing files",
            "Bash matching git push|rm |DROP ",
        ],
    )


# --- Axis 1: run size vs capacity --------------------------------------


def test_small_run_with_full_window_auto():
    """A 1% dispatch with a full window should auto-proceed."""
    d = evaluate(
        estimated_tokens=880,  # 1% of 88k capacity
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.AUTO
    assert d.run_pct_of_capacity == 1.0


def test_run_between_soft_and_hard_notifies():
    """A 10% dispatch (between 5% soft and 15% hard) notifies."""
    d = evaluate(
        estimated_tokens=8_800,  # 10% of 88k
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.NOTIFY
    assert "10.0%" in d.reason
    assert "soft limit" in d.reason


def test_run_above_hard_blocks():
    """A 20% dispatch (above 15% hard) blocks."""
    d = evaluate(
        estimated_tokens=17_600,  # 20% of 88k
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.BLOCK
    assert "hard limit" in d.reason


# --- Axis 2: window headroom -------------------------------------------


def test_low_window_warns_even_for_small_run():
    """When only 20% of the window remains, even a 1% run notifies.

    As the window depletes, the system warns regardless of single-run
    size — that is what axis 2 is for.
    """
    d = evaluate(
        estimated_tokens=880,  # tiny dispatch
        remaining_window_tokens=17_600,  # 20% of capacity remaining
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.NOTIFY
    assert "20.0% of the window remains" in d.reason


def test_very_low_window_blocks_even_for_small_run():
    """When <10% of the window remains, every dispatch blocks."""
    d = evaluate(
        estimated_tokens=100,
        remaining_window_tokens=4_400,  # 5% of capacity remaining
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.BLOCK
    assert "5.0% of the window remains" in d.reason


def test_window_fully_remaining_passes_for_normal_run():
    """A normal 2% dispatch with 100% window remaining is AUTO on both axes."""
    d = evaluate(
        estimated_tokens=1_760,  # 2% of 88k
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.AUTO


# --- Tie-breaking + worst-of semantics ---------------------------------


def test_block_when_both_axes_disagree_picks_worse():
    """One axis NOTIFY and the other BLOCK → final state BLOCK."""
    d = evaluate(
        estimated_tokens=8_800,  # 10% — NOTIFY on axis 1
        remaining_window_tokens=4_400,  # 5% — BLOCK on axis 2
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.BLOCK
    # Window reason wins because BLOCK is the worse state.
    assert "window remains" in d.reason


def test_combined_reason_when_both_axes_warn():
    """Both axes NOTIFY → final state NOTIFY, reason combines both."""
    d = evaluate(
        estimated_tokens=7_040,  # 8% — NOTIFY on axis 1
        remaining_window_tokens=17_600,  # 20% remaining — NOTIFY on axis 2
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.NOTIFY
    # Combined reason mentions both axes.
    assert "window remains" in d.reason
    assert "window capacity" in d.reason


# --- Hard-block overrides (unchanged semantics) -------------------------


def test_irreversibility_always_blocks_even_when_cheap():
    d = evaluate(
        estimated_tokens=50,
        remaining_window_tokens=88_000,
        is_irreversible=True,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.BLOCK
    assert "irreversible" in d.reason


def test_novelty_blocks_when_configured():
    d = evaluate(
        estimated_tokens=50,
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=True,
        config=_config(),
    )
    assert d.state == GateState.BLOCK
    assert "novel" in d.reason


def test_a_novel_pattern_is_held_then_flagged_then_proceeds_quietly():
    """Defect: the documented `notify` stage was never applied, and a pattern
    could only become familiar by running, which a held dispatch could not."""
    def at(runs):
        return evaluate(
            estimated_tokens=50,
            remaining_window_tokens=88_000,
            is_irreversible=False,
            is_novel_pattern=True,
            config=_config(),          # notify after 2 successful Runs, quiet after 3
            pattern_runs=runs,
        )

    assert (at(0).state, at(1).state) == (GateState.BLOCK, GateState.BLOCK)
    assert "first occurrence" in at(0).reason
    assert "1 successful Run(s) so far" in at(1).reason and "first occurrence" not in at(1).reason
    assert "Option 1 lets it run" in at(0).hint and "From 2 successful" in at(0).hint
    assert at(2).state == GateState.NOTIFY and "still new" in at(2).reason and at(2).hint is None
    assert at(3).state == GateState.AUTO


def test_a_pattern_that_is_only_flagged_does_not_soften_another_reason():
    d = evaluate(
        estimated_tokens=50_000,       # far over the hard limit of the test config
        remaining_window_tokens=88_000,
        is_irreversible=False,
        is_novel_pattern=True,
        config=_config(),
        pattern_runs=2,
    )
    assert d.state == GateState.BLOCK and "hard limit" in d.reason


def test_a_held_dispatch_is_given_every_ground_that_holds_it():
    """The Principal can let a held dispatch proceed, so no ground may hide behind another."""
    d = evaluate(
        estimated_tokens=50_000,           # far over the hard limit of the test config
        remaining_window_tokens=4_000,     # under the line at which the window holds a dispatch
        is_irreversible=True,
        is_novel_pattern=True,
        config=_config(),
        pattern_runs=0,
        irreversible_because="its Manifest declares the work irreversible",
    )
    assert d.state == GateState.BLOCK
    assert d.causes == ("irreversible", "novel", "window", "run_size")
    parts = d.reason.split("; also ")
    assert len(parts) == 4
    assert parts[0].startswith("action is irreversible") and parts[1].startswith("novel Manifest pattern")
    assert "hard limit" in parts[3]
    assert d.hint, "the way a new pattern becomes familiar is still explained"

    def of(**overrides):
        args = dict(estimated_tokens=50, remaining_window_tokens=88_000, is_irreversible=False,
                    is_novel_pattern=False, config=_config())
        return evaluate(**{**args, **overrides})

    new = of(is_novel_pattern=True, pattern_runs=0)
    assert new.causes == ("novel",) and "; also" not in new.reason
    assert of(estimated_tokens=50_000).causes == ("run_size",)
    assert of(remaining_window_tokens=4_000).causes == ("window",)
    assert of(estimated_tokens=50_000, remaining_window_tokens=4_000).causes == ("window", "run_size")
    # A dispatch the gate only flags, or passes, is held on no ground.
    flagged = of(estimated_tokens=6_000)
    assert flagged.state == GateState.NOTIFY and flagged.causes == ()
    assert of().state == GateState.AUTO and of().causes == ()


def test_irreversibility_says_what_makes_it_so():
    d = evaluate(
        estimated_tokens=50,
        remaining_window_tokens=88_000,
        is_irreversible=True,
        is_novel_pattern=False,
        config=_config(),
        irreversible_because="its Manifest declares the work irreversible",
    )
    assert d.state == GateState.BLOCK
    assert d.reason == ("action is irreversible (its Manifest declares the work irreversible); "
                        "mandatory peer review and Principal approval")


def test_exhausted_window_blocks():
    """remaining=0 → axis 2 is 0% remaining, which is below block threshold."""
    d = evaluate(
        estimated_tokens=1,
        remaining_window_tokens=0,
        is_irreversible=False,
        is_novel_pattern=False,
        config=_config(),
    )
    assert d.state == GateState.BLOCK


# --- Reversibility classifier ------------------------------------------


def test_is_action_irreversible_for_git_push():
    assert is_action_irreversible(
        tool_name="Bash",
        tool_input={"command": "git push origin main"},
        irreversible_patterns=["Bash matching git push|rm "],
    )


def test_is_action_irreversible_for_web_fetch():
    assert is_action_irreversible(
        tool_name="WebFetch",
        tool_input={"url": "https://example.com"},
        irreversible_patterns=["any non-localhost network call"],
    )


def test_is_action_reversible_for_local_read():
    assert not is_action_irreversible(
        tool_name="Read",
        tool_input={"file_path": "/tmp/file"},
        irreversible_patterns=["Bash matching git push", "any non-localhost network call"],
    )


def test_write_to_existing_files_pattern_blocks_existing_file(tmp_path):
    target = tmp_path / "existing.py"
    target.write_text("print('old')\n")
    assert is_action_irreversible(
        tool_name="Write",
        tool_input={"file_path": str(target)},
        irreversible_patterns=["Write to existing files"],
    )


def test_write_to_existing_files_pattern_allows_new_file(tmp_path):
    target = tmp_path / "new.py"
    assert not is_action_irreversible(
        tool_name="Write",
        tool_input={"file_path": str(target)},
        irreversible_patterns=["Write to existing files"],
    )


# --- What makes a dispatch irreversible ---------------------------------

_DISPATCH = {"subagent_type": "devops", "description": "release", "prompt": "Tag the release."}
_TRIPWIRE = ["Dispatch matching git push|rm -rf|drop table"]


def test_a_manifest_can_declare_its_work_irreversible():
    manifest = {"task": "tag-release", "constraints": {"irreversible": True}}
    assert dispatch_irreversibility("Agent", _DISPATCH, manifest, []) == \
        "its Manifest declares the work irreversible"
    for undeclared in ({"task": "tag-release", "constraints": {"irreversible": False}},
                       {"task": "tag-release", "constraints": {}}, {"task": "tag-release"}, None):
        assert dispatch_irreversibility("Agent", _DISPATCH, undeclared, []) is None


def test_what_a_dispatch_asks_for_is_matched_against_the_projects_list():
    """Defect: the default entries named single commands and writes, which the
    gate never sees, so no dispatch was ever held as irreversible."""
    asks = {**_DISPATCH, "prompt": "Commit, then `git push --force origin main`."}
    assert dispatch_irreversibility("Agent", asks, None, _TRIPWIRE) == "the dispatch mentions `git push`"
    shouting = {**_DISPATCH, "prompt": "Then DROP TABLE users;"}
    assert dispatch_irreversibility("Agent", shouting, None, _TRIPWIRE) == "the dispatch mentions `DROP TABLE`"
    assert dispatch_irreversibility("Agent", _DISPATCH, None, _TRIPWIRE) is None
    # The Manifest's own words count as what is asked for.
    manifest = {"task": "cleanup", "acceptance": ["build output removed with rm -rf build"]}
    assert dispatch_irreversibility("Agent", _DISPATCH, manifest, _TRIPWIRE) == "the dispatch mentions `rm -rf`"


def test_entries_written_for_single_commands_never_match_a_dispatch():
    legacy = ["Write to existing files", "Bash matching git push|rm |DROP |DELETE ",
              "any non-localhost network call"]
    asks = {**_DISPATCH, "prompt": "Please confirm the form, then git push and DELETE the rows."}
    assert dispatch_irreversibility("Agent", asks, None, legacy) is None


def test_a_plain_phrase_and_a_broken_expression():
    asks = {**_DISPATCH, "prompt": "Deploy to production once the checks pass."}
    assert dispatch_irreversibility("Agent", asks, None, ["deploy to production"]) == \
        "it matches the project's list of irreversible actions"
    assert dispatch_irreversibility("Agent", asks, None, []) is None
    # An entry the gate cannot read holds the dispatch and names the entry: a tripwire that is
    # not there should be heard of at the first dispatch. A readable entry that matches says so.
    broken = dispatch_irreversibility("Agent", asks, None, ["Dispatch matching (unclosed"])
    assert broken == ("so treated, because the entry `Dispatch matching (unclosed` in "
                      "`irreversible_actions` is not a valid expression and could not be checked")
    assert dispatch_irreversibility("Agent", asks, None,
                                    ["Dispatch matching (unclosed", "Dispatch matching deploy to prod"]) == \
        "the dispatch mentions `Deploy to prod`"
    # An expression that can match nothing at all (an empty match) is not a mention.
    assert dispatch_irreversibility("Agent", asks, None, ["Dispatch matching x*"]) is None
    # What is quoted back is one line and short.
    wide = dispatch_irreversibility("Agent", {**_DISPATCH, "prompt": "z" * 200}, None, ["Dispatch matching z+"])
    assert wide == "the dispatch mentions `" + "z" * 57 + "...`"


# --- Config loader ------------------------------------------------------


def test_load_budget_config_defaults_to_known_values(tmp_path):
    cfg = load_budget_config(
        user_path=tmp_path / "missing-user.yaml",
        project_path=tmp_path / "missing-project.yaml",
    )
    assert cfg.run_soft_pct_of_capacity == 20.0
    assert cfg.run_hard_pct_of_capacity == 40.0
    assert cfg.window_warn_pct_remaining == 30.0
    assert cfg.window_block_pct_remaining == 10.0
    assert cfg.window_capacity_tokens == 88_000
    # The default list describes what a dispatch asks for: the gate judges
    # dispatches, and never saw the single commands earlier entries named.
    assert cfg.irreversible_actions
    assert all(a.startswith("Dispatch matching ") for a in cfg.irreversible_actions)


def test_a_list_from_an_earlier_version_is_not_left_without_a_dispatch_entry(tmp_path):
    """A project adopted earlier has the three shipped entries in its own file. None of them
    can match a dispatch, so the default entry is read alongside them."""
    default = load_budget_config(user_path=tmp_path / "none", project_path=tmp_path / "none").irreversible_actions

    def in_force(yaml_text: str) -> list[str]:
        project = tmp_path / "budgets.yaml"
        project.write_text(yaml_text)
        return load_budget_config(user_path=tmp_path / "none", project_path=project).irreversible_actions

    earlier = ("irreversible_actions:\n  - \"Write to existing files\"\n"
               "  - \"Bash matching git push|rm |DROP |DELETE \"\n  - \"any non-localhost network call\"\n")
    assert in_force(earlier) == ["Write to existing files", "Bash matching git push|rm |DROP |DELETE ",
                                 "any non-localhost network call", *default]
    asks = {"subagent_type": "devops", "description": "release", "prompt": "Then git push the tag."}
    assert dispatch_irreversibility("Agent", asks, None, in_force(earlier)) == "the dispatch mentions `git push`"

    # A list that says something about dispatches is taken as written, and so is an empty one.
    assert in_force("irreversible_actions:\n  - \"Bash matching rm \"\n  - \"deploy to production\"\n") == \
        ["Bash matching rm ", "deploy to production"]
    assert in_force("irreversible_actions:\n  - \"Dispatch matching publish\"\n") == ["Dispatch matching publish"]
    assert in_force("irreversible_actions: []\n") == []
    # A key with nothing under it is read as the default, not as an error.
    assert in_force("irreversible_actions:\n") == default


def test_load_budget_config_project_overrides_user(tmp_path):
    user = tmp_path / "user.yaml"
    user.write_text("thresholds:\n  run_soft_pct_of_capacity: 3\n")
    project = tmp_path / "project.yaml"
    project.write_text("thresholds:\n  run_soft_pct_of_capacity: 7\n")
    cfg = load_budget_config(user_path=user, project_path=project)
    assert cfg.run_soft_pct_of_capacity == 7.0
    # User-level value passes through where Project does not override; this
    # falls through to the built-in default for the hard threshold.
    assert cfg.run_hard_pct_of_capacity == 40.0
