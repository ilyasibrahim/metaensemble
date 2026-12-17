"""Cost-gate evaluation — two-axis decision for MetaEnsemble dispatches.

The cost gate answers one question on every dispatch: *should this Run
auto-proceed, notify the Principal in passing, or block for explicit
approval?* The answer is the worst of two axes, with irreversibility
and novelty as independent hard-blocks on top.

Both axes are anchored to the WINDOW CAPACITY — a fixed reference the
Principal can reason about — rather than to a moving denominator like
"percent of remaining window."

Axis 1 — run size (vs capacity):
    AUTO    when run_pct <= run_soft
    NOTIFY  when run_soft < run_pct <= run_hard
    BLOCK   when run_pct > run_hard

Axis 2 — window headroom (vs capacity):
    AUTO    when remaining_pct >= window_warn
    NOTIFY  when window_block <= remaining_pct < window_warn
    BLOCK   when remaining_pct < window_block

Final = worst(Axis 1, Axis 2). Irreversibility and novelty are hard-block
overrides on top, and the reason of a held dispatch names every ground that
holds it. A pattern stops being novel by running: it is held until it
has finished successfully `drop_to_notify_after_n_runs` times, flagged until
`drop_to_auto_after_n_runs`, and proceeds quietly after that.

The gate judges a dispatch. It does not see the commands an Executor goes on
to run, so "irreversible" here is a property of the work a dispatch asks for:
its Manifest declares it, or its instructions match the project's list.

Defaults (configurable via budgets.yaml):
    run_soft_pct_of_capacity   = 20   (20% of capacity = a substantive dispatch)
    run_hard_pct_of_capacity   = 40   (40% = an outsized dispatch)
    window_warn_pct_remaining  = 30   (warn when < 30% of window remains)
    window_block_pct_remaining = 10   (block all when < 10% remains)
    window_capacity_tokens     = 88000 (Max-5 cap; override per plan)

Capacity is normally derived live from the runtime's `rate_limits`
feed (see metaensemble.lib.native_state); the configured number is the
fallback when no fresh native data is available.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from metaensemble.lib.config import BudgetConfig


class GateState(str, Enum):
    AUTO = "auto"
    NOTIFY = "notify"
    BLOCK = "block"

    def worse_than(self, other: "GateState") -> bool:
        order = {GateState.AUTO: 0, GateState.NOTIFY: 1, GateState.BLOCK: 2}
        return order[self] > order[other]


@dataclass(frozen=True)
class CostGateDecision:
    """Outcome of cost-gate evaluation.

    `run_pct_of_capacity` and `remaining_pct_of_capacity` are the values
    the gate decides on. `estimated_pct_of_window` carries the same
    number as `run_pct_of_capacity` and exists for callers that want
    a single percentage to render without inspecting both axes.
    """

    state: GateState
    reason: str
    estimated_pct_of_window: float
    run_pct_of_capacity: float = 0.0
    remaining_pct_of_capacity: float = 0.0
    # A line for the Principal on what changes the gate's answer next time.
    hint: str | None = None
    # Each ground on which the gate holds the dispatch (state BLOCK). The
    # reason names every one of them, and the Principal's approval covers
    # the ones it named.
    causes: tuple[str, ...] = ()


CAUSE_IRREVERSIBLE = "irreversible"
CAUSE_NOVEL = "novel"
CAUSE_WINDOW = "window"
CAUSE_RUN_SIZE = "run_size"


def _evaluate_run_axis(
    estimated_tokens: int,
    capacity: int,
    config: BudgetConfig,
) -> tuple[GateState, str, float]:
    """Score the run-size axis against capacity."""
    pct = (estimated_tokens / max(capacity, 1)) * 100.0
    if pct > config.run_hard_pct_of_capacity:
        return (
            GateState.BLOCK,
            f"this dispatch is {pct:.1f}% of window capacity "
            f"(hard limit {config.run_hard_pct_of_capacity:.0f}%)",
            pct,
        )
    if pct > config.run_soft_pct_of_capacity:
        return (
            GateState.NOTIFY,
            f"this dispatch is {pct:.1f}% of window capacity "
            f"(soft limit {config.run_soft_pct_of_capacity:.0f}%)",
            pct,
        )
    return GateState.AUTO, f"this dispatch is {pct:.1f}% of window capacity", pct


def _evaluate_window_axis(
    remaining_window_tokens: int,
    capacity: int,
    used_tokens: int,
    config: BudgetConfig,
) -> tuple[GateState, str, float]:
    """Score the window-headroom axis against capacity.

    When observed usage already exceeds the configured capacity, the
    capacity setting is almost certainly wrong for the user's plan. In
    that case the window axis cannot give a trustworthy signal, so we
    return AUTO and let the run-size axis (which is anchored to the same
    capacity but at least compares apples to apples for the dispatch
    being evaluated) carry the gate alone.
    """
    if used_tokens > capacity:
        return (
            GateState.AUTO,
            "configured capacity is below observed usage; treating window "
            "as unconstrained — fix `window_capacity_tokens` in budgets.yaml",
            0.0,
        )
    remaining_pct = (max(remaining_window_tokens, 0) / max(capacity, 1)) * 100.0
    if remaining_pct < config.window_block_pct_remaining:
        return (
            GateState.BLOCK,
            f"only {remaining_pct:.1f}% of the window remains "
            f"(block threshold {config.window_block_pct_remaining:.0f}%)",
            remaining_pct,
        )
    if remaining_pct < config.window_warn_pct_remaining:
        return (
            GateState.NOTIFY,
            f"only {remaining_pct:.1f}% of the window remains "
            f"(warn threshold {config.window_warn_pct_remaining:.0f}%)",
            remaining_pct,
        )
    return GateState.AUTO, f"{remaining_pct:.1f}% of window remains", remaining_pct


def evaluate(
    *,
    estimated_tokens: int,
    remaining_window_tokens: int,
    is_irreversible: bool,
    is_novel_pattern: bool,
    config: BudgetConfig,
    window_capacity_tokens: int | None = None,
    used_window_tokens: int | None = None,
    irreversible_because: str | None = None,
    pattern_runs: int | None = None,
) -> CostGateDecision:
    """Two-axis cost-gate evaluation. Pure function; no I/O.

    The final state is the worst of (run-size, window-headroom).
    Irreversibility and novelty are independent hard-block overrides
    on top so they show up with their own reason strings rather than
    being averaged into a percentage.

    `used_window_tokens` is optional; when supplied it allows the gate
    to detect the misconfigured-capacity case (observed usage exceeds
    configured capacity) and degrade the window axis to AUTO rather
    than block the Principal on a wrong cap. When not supplied, the
    gate infers used = capacity - remaining, which is correct as long
    as the caller hasn't independently observed over-capacity usage.

    `irreversible_because` says what makes the work irreversible, for the
    surfaced reason. `pattern_runs` is how many times this Manifest pattern
    has finished successfully. With it, a novel pattern is held only until
    `novelty_drop_to_notify_after` successes and flagged until
    `novelty_drop_to_auto_after`. Without it, a novel pattern is held.
    """
    capacity = (
        window_capacity_tokens
        if window_capacity_tokens is not None
        else config.window_capacity_tokens
    )
    if capacity <= 0:
        capacity = 1

    run_state, run_reason, run_pct = _evaluate_run_axis(
        estimated_tokens, capacity, config
    )
    used_tokens = (
        used_window_tokens
        if used_window_tokens is not None
        else max(0, capacity - max(0, remaining_window_tokens))
    )
    win_state, win_reason, win_pct = _evaluate_window_axis(
        remaining_window_tokens, capacity, used_tokens, config
    )
    novelty = _novelty_stage(is_novel_pattern, pattern_runs, config)

    # Irreversibility and novelty hold a dispatch whatever it costs, and
    # they lead the reason. An axis that would hold it as well is named
    # after them: the Principal can let a held dispatch proceed, so the
    # reason has to show every ground for holding it.
    holds: list[tuple[str, str]] = []
    if is_irreversible:
        because = f" ({irreversible_because})" if irreversible_because else ""
        holds.append((
            CAUSE_IRREVERSIBLE,
            f"action is irreversible{because}; mandatory peer review and Principal approval",
        ))
    if novelty is GateState.BLOCK:
        if pattern_runs:
            holds.append((
                CAUSE_NOVEL,
                f"novel Manifest pattern ({pattern_runs} successful Run(s) so far); "
                "blocks for Principal review",
            ))
        else:
            holds.append((
                CAUSE_NOVEL,
                "novel Manifest pattern; first occurrence blocks for Principal review",
            ))
    if holds:
        if win_state is GateState.BLOCK:
            holds.append((CAUSE_WINDOW, win_reason))
        if run_state is GateState.BLOCK:
            holds.append((CAUSE_RUN_SIZE, run_reason))
        direct_pct = (estimated_tokens / capacity) * 100.0
        return CostGateDecision(
            state=GateState.BLOCK,
            reason="; also ".join(text for _cause, text in holds),
            estimated_pct_of_window=direct_pct,
            run_pct_of_capacity=direct_pct,
            remaining_pct_of_capacity=(max(remaining_window_tokens, 0) / capacity) * 100.0,
            hint=_novelty_hint(config) if novelty is GateState.BLOCK else None,
            causes=tuple(cause for cause, _text in holds),
        )

    # Final state is the worst of the two axes.
    if win_state.worse_than(run_state):
        return CostGateDecision(
            state=win_state, reason=win_reason,
            causes=(CAUSE_WINDOW,) if win_state is GateState.BLOCK else (),
            estimated_pct_of_window=run_pct,
            run_pct_of_capacity=run_pct,
            remaining_pct_of_capacity=win_pct,
        )
    if run_state.worse_than(win_state):
        return CostGateDecision(
            state=run_state, reason=run_reason,
            causes=(CAUSE_RUN_SIZE,) if run_state is GateState.BLOCK else (),
            estimated_pct_of_window=run_pct,
            run_pct_of_capacity=run_pct,
            remaining_pct_of_capacity=win_pct,
        )
    # Tie — both AUTO, both NOTIFY, or both BLOCK. Pick the run reason for
    # AUTO (informational), the window reason for NOTIFY/BLOCK (the more
    # actionable framing — the Principal can fix window pressure by waiting
    # for the next bucket, while run size requires a Manifest change).
    if run_state is GateState.AUTO:
        if novelty is GateState.NOTIFY:
            # Nothing else raises this dispatch, and the pattern has run, but
            # not yet often enough to proceed without a word.
            return CostGateDecision(
                state=GateState.NOTIFY,
                reason=(
                    f"Manifest pattern is still new ({pattern_runs} successful Run(s)); "
                    f"it proceeds quietly from {config.novelty_drop_to_auto_after}"
                ),
                estimated_pct_of_window=run_pct,
                run_pct_of_capacity=run_pct,
                remaining_pct_of_capacity=win_pct,
            )
        return CostGateDecision(
            state=GateState.AUTO, reason=run_reason,
            estimated_pct_of_window=run_pct,
            run_pct_of_capacity=run_pct,
            remaining_pct_of_capacity=win_pct,
        )
    combined = f"{win_reason}; also {run_reason}"
    return CostGateDecision(
        state=run_state, reason=combined,
        causes=(CAUSE_WINDOW, CAUSE_RUN_SIZE) if run_state is GateState.BLOCK else (),
        estimated_pct_of_window=run_pct,
        run_pct_of_capacity=run_pct,
        remaining_pct_of_capacity=win_pct,
    )


def _novelty_stage(
    is_novel_pattern: bool, pattern_runs: int | None, config: BudgetConfig
) -> GateState | None:
    """Where a Manifest pattern stands: held, flagged, or no longer novel."""
    if not (is_novel_pattern and config.novelty_block_first_run):
        return None
    if pattern_runs is None:
        return GateState.BLOCK
    if pattern_runs >= config.novelty_drop_to_auto_after:
        return None
    if pattern_runs >= config.novelty_drop_to_notify_after:
        return GateState.NOTIFY
    return GateState.BLOCK


def _novelty_hint(config: BudgetConfig) -> str:
    return (
        "this Role has not yet finished this Manifest task successfully "
        f"{config.novelty_drop_to_notify_after} time(s). Option 1 lets it run. "
        f"From {config.novelty_drop_to_notify_after} successful Run(s) the gate only flags "
        f"the pattern, and from {config.novelty_drop_to_auto_after} it proceeds quietly."
    )


# --- Reversibility classifier -------------------------------------------

# A list entry of this form is a regular expression, matched without regard
# to case against what a dispatch asks for: its prompt and description, and
# its Manifest's task and acceptance criteria.
DISPATCH_PATTERN_PREFIX = "Dispatch matching "


def dispatch_irreversibility(
    tool_name: str,
    tool_input: dict,
    manifest: dict | None,
    irreversible_patterns: list[str],
) -> str | None:
    """Why this dispatch asks for work that cannot be undone, or None.

    Two things make it so. Its Manifest says so (`constraints.irreversible`),
    which is the Coordinator's statement about the work. Or what it asks for
    matches the project's list, which is a tripwire: a phrase is a reason to
    ask the Principal, not proof.
    """
    manifest = manifest if isinstance(manifest, dict) else {}
    if (manifest.get("constraints") or {}).get("irreversible") is True:
        return "its Manifest declares the work irreversible"

    asked: list[str] = []
    if isinstance(tool_input, dict):
        asked.extend(v for v in tool_input.values() if isinstance(v, str))
    if isinstance(manifest.get("task"), str):
        asked.append(manifest["task"])
    asked.extend(a for a in manifest.get("acceptance") or [] if isinstance(a, str))
    text = "\n".join(asked)
    unreadable: str | None = None
    for pattern in irreversible_patterns:
        if not pattern.startswith(DISPATCH_PATTERN_PREFIX):
            continue
        try:
            found = re.search(pattern[len(DISPATCH_PATTERN_PREFIX):], text, re.IGNORECASE)
        except re.error:
            unreadable = unreadable or pattern
            continue
        mention = " ".join(found.group(0).split()) if found else ""
        if mention:
            if len(mention) > 60:
                mention = mention[:57] + "..."
            return f"the dispatch mentions `{mention}`"

    if is_action_irreversible(tool_name, tool_input, irreversible_patterns):
        return "it matches the project's list of irreversible actions"
    if unreadable is not None:
        # When in doubt the gate holds. An entry it cannot read is a tripwire
        # that is not there, and the Principal should hear of that from the
        # gate, at the first dispatch, with the entry named.
        return (
            f"so treated, because the entry `{unreadable}` in `irreversible_actions` "
            "is not a valid expression and could not be checked"
        )
    return None


_FILE_MUTATION_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def _targets_existing_file(tool_name: str, tool_input: dict) -> bool:
    """True when a file-mutating tool targets a file already on disk."""
    if tool_name not in _FILE_MUTATION_TOOLS or not isinstance(tool_input, dict):
        return False
    for key in ("file_path", "path", "notebook_path"):
        raw = tool_input.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        try:
            if candidate.exists() and candidate.is_file():
                return True
        except OSError:
            continue
    return False


def is_action_irreversible(
    tool_name: str,
    tool_input: dict,
    irreversible_patterns: list[str],
) -> bool:
    """Match a tool invocation against the configured irreversible-action list.

    The default patterns are written as human-readable hints in `budgets.yaml`
    and matched here against the actual tool name and parameters. This is a
    conservative classifier: when in doubt, return True so the cost gate
    blocks for explicit Principal review.
    """
    haystacks = [tool_name]
    if isinstance(tool_input, dict):
        for v in tool_input.values():
            if isinstance(v, str):
                haystacks.append(v)
    joined = " ".join(haystacks)

    for pattern in irreversible_patterns:
        if pattern.startswith(DISPATCH_PATTERN_PREFIX):
            # Judged by `dispatch_irreversibility`, against what is asked for.
            continue
        if pattern.startswith("Bash matching "):
            if tool_name == "Bash":
                regex = pattern[len("Bash matching ") :]
                if re.search(regex, joined):
                    return True
            continue
        if pattern == "Write to existing files":
            if _targets_existing_file(tool_name, tool_input):
                return True
            continue
        if pattern == "any non-localhost network call":
            if tool_name in {"WebFetch", "WebSearch"}:
                return True
            continue
        if pattern.lower() in joined.lower():
            return True

    return False
