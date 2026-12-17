# MetaEnsemble System Card

Version: 0.4.0
Last updated: 2026-12-04
Author: MetaEnsemble project

This system card sits next to MetaEnsemble's documented capability
claims and names — as plainly as possible — what the system does well,
what it does not yet do well, and which limitations the Principal should
account for.

## Intended use

MetaEnsemble is a personal-scale orchestration substrate for an
individual Principal running ensembles of cognitive
agents through Claude Code. It is meant for solo founders, individual
researchers, and small teams who want persistent specialist identities,
typed handoffs, institutional memory, calibrated escalation, and
accountable review without standing up a hosted multi-agent platform.

Concrete use cases this release supports:

- Dispatching one or more Executors of a Role for software-engineering
  tasks (implementation, refactor, review, doc updates, test addition).
- Maintaining persistent Executor identities across sessions. Every
  Run's report is saved in the project, and a standing Executor is
  handed a short history of its own Runs (how each ended, how far it
  was verified, where its report is) when it is dispatched again.
- Recording Run metadata (model, tool use, token cost, files touched,
  output, outcome) for later audit and continuity, with what the agent
  reported, what the runtime established, and what a check verified
  kept as separate fields.
- Surface-level dispatch protocols: solo, fanout, consensus, peer
  review. This release validates planning, markers, and guardrails for
  these modes; it does not yet publish a live end-to-end reliability
  metric for each multi-Executor mode.
- Local cost gating via threshold-based decisions surfaced as
  structured options.
- Deliverable checks for Runs that report success: built-in five-axis
  Python runners for `.py` files (when the local toolchain is
  installed), and the same five axes via project-configured
  `axis_commands` in `quality.yaml` for other files. Each axis reports
  passed, failed, not run or disabled, and a Run is recorded as verified
  only when every enabled axis ran and passed.
- Acting only inside a project that has adopted the framework. A session
  anywhere else is left alone and nothing is written there.

## Intended *not*-use

MetaEnsemble is **not** intended for:

- High-stakes irreversible decisions without explicit Principal review.
- Production-scale multi-tenant workloads. The Ledger is SQLite on the
  Principal's machine; use of one project's Ledger from several
  machines, or over a synced folder, is not supported.
- Domain-specific classification or scoring where calibrated confidence is
  required and not yet measured for that domain. MetaEnsemble can route and
  record such work, but the eval harness does not certify domain
  accuracy.
- Replacing human specialist judgment on tasks that require tacit
  knowledge, embodied practice, or political/social context that does
  not transit through text.

## Evaluated capabilities

The evaluation harness exists at `evals/` and is documented in
`evals/README.md`. As of v0.4.0:

| Capability | Coverage | Evidence |
|---|---|---|
| Install / uninstall lifecycle | Unit + integration tests; uninstall round-trip and idempotency in CI. | `metaensemble/tests/test_installer.py` |
| Adoption boundary | The hooks are driven as subprocesses, the way the installed launcher runs them, from the adopted root, a subfolder, a folder that moved out of the project, a folder with a state folder and no adoption record, and a folder that holds its own copy of the package. No project state is written without an adoption record. An adoption record copied into another folder adopts nothing there, a moved project is adopted again where it is, a copy gets a record of its own, a linked git worktree still records into the project it belongs to, and a folder that only claims to be one records nothing. | `metaensemble/tests/test_fit_to_adopt.py`, `test_migration.py` |
| Run recording on evidence | Foreground and background dispatches, fan-out in one session, a blocked stop, a handed-back report, a session that ends mid-Run, and a Run nobody saw end. A stop that nothing confirmed is followed through every way its record can be closed (the session ending, the horizon, `metaensemble reconcile`), with the runtime listing the agent at the same moment, a second later, six seconds later and not at all: none of them records a completion. The same is checked for a stop that another hook blocked when no later stop is seen, for a stop whose transcript cannot be read, and for an agent the runtime's list never showed. A token total that the dispatch result contradicts must come out as a floor. The Ledger is also given rows that say more than their evidence, and refuses them. Each dispatch is also replayed with its events duplicated, reordered and repeated after the write, and must give the same record. The event order and payload fields the hooks rely on were observed on Claude Code 2.1.334 and 2.1.337. | `metaensemble/tests/test_fit_to_adopt.py`, `test_agentid_lifecycle.py`, `test_reconcile.py` |
| Snapshot, restore and migration | A snapshot keeps Runs still in the write-ahead log; restore returns every table; a migration is idempotent, resumes after an interruption at each step, puts the snapshot back when it cannot finish, and rolls back to the earlier shape. The round trip was also run against the released 0.3.0 package: after a rollback, 0.3.0 reads and appends to the Ledger. | `metaensemble/tests/test_migration.py` |
| Continuity | A standing Executor is handed its history at dispatch; a fresh one is not; `relaunch` renders the recorded history. | `metaensemble/tests/test_fit_to_adopt.py`, `test_relaunch.py` |
| The gates and the Principal's decisions | A dispatch the cost gate holds is given an id, and a choice is recorded against it. Option 1 lets the same dispatch through once: not a changed prompt, parameter or Manifest, not another session's, not a second time, and not when the gate has a further ground to hold it. When two callers reach for one approval, one gets it. A new Manifest pattern is held, then flagged, then quiet, as its Runs succeed. A dispatch whose Manifest declares the work irreversible, or whose instructions match the project's list, is held, and a list written for an earlier version still holds one. A dispatch that names a Manifest the hook cannot find is refused. The verdict on a flagged Deliverable is given with its four options, also for a Run that ran in the background, and a choice on it is recorded with what the check found. The Ledger refuses a decision that no gate offered. The guide's examples of each surface are compared, word for word, with what the hooks print. | `metaensemble/tests/test_decisions.py`, `test_cost_gate.py`, `test_hooks.py` |
| Protocol enforcement (`fanout`/`consensus` N≥2) | Deterministic block in PreToolUse hook; 4 tests. | `metaensemble/tests/test_hooks.py::test_pre_task_rejects_fanout_one` and siblings |
| Ledger field completeness (role version, model, tool_use, files_touched, deliverable_ref, cache tokens) | Schema migrations 002/003 + transcript walker + file-tool event hook + post-task hook wiring + schema-completeness tests. | `metaensemble/tests/test_ledger_schema_complete.py`, `metaensemble/tests/test_hooks.py::test_file_event_records_files_touched_for_post_task` |
| Hook security invariants | Pattern + AST audit. | `metaensemble/tests/test_hook_security_invariants.py` |
| Eval harness | Replay/smoke/full tiers + Wilson CI + pass@budget metrics. The full tier runs Suite-A software tasks live in sandboxed workspaces with graded acceptance; first full cycle shipped 2026-07-04 (320 runs, 8 cells × 8 tasks × 5 seeds — report checked in at `evals/reports/20260704T140844Z-full.md`). | `metaensemble/tests/test_eval_harness.py`, `metaensemble/tests/test_eval_suite_a_e2e.py` |
| Performance benchmarks | Hook p95 <100ms, ledger query p95 <10ms — `test_perf_hooks.py`, `test_perf_ledger.py`. | CI-gated. |

**The quality-per-token claim is now measured — and, at the tested
budget, not supported against the best single-agent baseline.** The
first full-tier calibration ran on 2026-07-04: 320 live runs — 8 cells
(B1–B4 baselines, `MM_full`, three ablations) × 8 Suite-A software
tasks × 5 seeds — at a USD 0.60 per-run cap, executor `claude-sonnet-5`
(exact IDs from run payloads), observed cost USD 140.55, report checked
in at `evals/reports/20260704T140844Z-full.md`. The cycle ran on v0.3.0
and has not been re-run. Version 0.4.0 changes where the framework
writes, what it records, how the deliverable check judges, and what the
cost gate holds and lets through on the Principal's choice; it does not
otherwise change how work is dispatched. The figures below therefore
describe v0.3.0, and the quality-gate ablation in particular should be
read as a measurement of that version's gate. Three findings:

1. **Quality parity, cost penalty.** `MM_full` matches single-agent
   acceptance quality (33/40 vs 34–35/40 raw pass) but spends 1.55× the
   tokens of `B4_best_prompt`, so at the cap its `pass@budget` is 0.400
   (95% CI 0.263–0.554) against B4's 0.800 (95% CI 0.652–0.895). Gate
   D-8 (overhead ≤ 2.0×) passes; gate D-9 (failed-run waste ≤ 10%)
   fails at 62.9%. Per this project's own claim discipline, the
   superiority claim stays unclaimable.
2. **The primitives are load-bearing within the orchestrated regime.**
   Every ablation degrades `MM_full`: removing the Manifest collapses
   `pass@budget` from 0.400 to 0.075 and raw quality from 33/40 to
   23/40; removing the quality gate, 0.175; removing the Ledger, 0.350.
3. **Structure beats naive delegation.** The runtime's default-subagent
   baseline (B3) scores 0.175 — `MM_full` more than doubles it among
   delegating regimes.

Scope: the eight tasks fit comfortably in a single agent's context —
the regime where the theory itself predicts orchestration is overhead.
Whether the coordination premium inverts on work exceeding one context
is the next measurable hypothesis, not an assumption. The
domain-classification half of the original condition (an independently
labeled calibration set for Suite-B-style work) also remains open.

## Evidence FAQ

### Do you have evidence MetaEnsemble produces higher-quality outputs?

Measured, with scope. The 2026-07-04 full-tier calibration (above)
shows acceptance-quality **parity** with strong single-agent baselines
on small software tasks, at a 1.55× token premium that halves
budget-compliant pass rate at a fixed cap — so the answer to "does it
beat a strong single agent on quality per token here" is **no** for
this task class. What the same data does establish, with n=40 per cell:
the protocol's primitives are individually load-bearing (every ablation
degrades it, the Manifest most), and the full protocol more than
doubles the runtime's default-subagent baseline among delegating
regimes. Still unmeasured: routing accuracy, per-mode (fan-out /
consensus) reliability, and behavior on work larger than one context —
none of which may be claimed.

### What evaluation numbers are required before stronger claims?

The 2026-07-04 cycle satisfies the original bar for the software-task
claim: baseline cells and MetaEnsemble cells on the same task set,
exact model IDs recorded, and the report checked in. A superiority
claim would additionally require a task set where D-9 passes and
`MM_full` leads the best single-agent baseline on `pass@budget` or
`quality_per_1k_tokens` — plausibly the beyond-one-context regime, which
needs its own fixture suite. Domain-classification claims still require
an independently labeled calibration set.

## Known limitations

### Calibration

Software-task calibration is measured (2026-07-04 full-tier cycle,
above): the results bound what may be claimed — parity with strong
single-agent baselines at a 1.55× token premium on tasks that fit one
context, load-bearing primitives, and dominance over naive delegation.
The tested regime is the theory's own worst case; the beyond-one-context
regime has no fixture suite yet and nothing about it may be claimed.

Domain classification remains uncalibrated. The shipped classification
smoke suite has 12 items — a **smoke suite** confirming the pipeline
runs end-to-end, not a calibration set, and it does not define
MetaEnsemble's product scope. Domain claims require an independently
labeled set matching the domain being claimed; until that exists, any
"High confidence" reading from the model should be treated as
suggestive, not authoritative.

### Failure-mode catalog

A documented failure-mode catalog for each claimed domain is a deliverable
of the first full eval cycle. The smoke suite does not exercise enough
domain variety to support such a catalog in this release.

### Model recording

The `runs.model` column records the runtime-observed model when one is
available, and `runs.model_source` records where the value came from:
`result` (the dispatch result's own `resolvedModel`), `transcript`, a
fresh session-matched `statusline` snapshot, or `tier_fallback`. When
neither a result nor a transcript supplies a model (some runtime
versions, a broken transcript), the recorded model falls back to the
requested tier, which is not an exact model ID. The
`requested_model_tier` column carries the Manifest's request separately
so drift is visible rather than hidden.

### What a Run record can and cannot tell you

A Run is written once, on evidence of how it ended, and the row says
which evidence (`end_evidence`). Four limits follow.

- **A reported outcome is a reading of text.** `reported_outcome` is
  classified from the wording of the agent's delivered report. It is
  stored as a report and displayed as `ok (reported)`. Only
  `verified_state` says that a check ran, and it says `verified` only
  when every enabled axis ran and passed.
- **Some ends are not observed.** An external termination (`kill -9`, a
  runtime crash) fires no hook. The Run stays pending, and its record is
  closed as `unknown` at the first session start after the retention
  horizon (seven days by default) or when the Principal runs
  `metaensemble reconcile`. Neither of those is evidence that the Run
  ended, and the time on such a row is when the record was closed. It is
  recorded as `budget_exceeded` only when the parent transcript holds
  the runtime's max-budget marker. `unknown` is a statement about the
  record, not about the work.
- **Confirming that a background agent ended depends on the runtime.**
  A stop is an attempt that another hook can block. What confirms it is
  the `background_tasks` list the runtime sends with the Stop event, on
  which a finished agent no longer appears. The list counts only for an
  agent it has shown before, at a turn end while the agent ran or at
  the agent's own stop. Where it was observed, the list names an agent
  by the agent's id. Nothing promises that, so an agent the list has
  never shown is not taken to be gone. When the runtime does not send
  that list, or never shows the agent on it, no stop is confirmed and a
  background Run is written when its session ends. That includes an
  agent its session stops before any turn has ended: no stop event
  follows, and its Run is recorded at the session's end, as
  `interrupted`. A Run closed after a stop that was never
  confirmed keeps its report and what it reported, and is recorded as
  `unknown`. It is never said to have completed. This is deliberately
  cautious: some of those Runs did complete, and the record does not say
  so, because nothing observed tells them from the ones that carried on.
  The same holds for a stop that the runtime followed with a listing of
  the agent as running. A list drawn up a moment before the stop cannot
  be told from a stop that was blocked, so that stop is not confirmed,
  and no margin of seconds is used to decide. It holds as well for a
  stop the agent's own transcript shows it carried on from: the
  transcript ends with something said to the agent after it had
  finished, or holds work stamped after the stop. That is what a
  blocked stop leaves behind when no later stop is seen. The first sign
  does not depend on any clock. The second compares a time the runtime
  wrote with one the hook took: a record the runtime stamped later than
  it was made would read as work after the stop, and the Run would be
  recorded as `unknown`. A stop is confirmed only on what that
  transcript shows: when there is no transcript of the agent's own to
  read, a blocked stop cannot be told from one that was the end, and
  the stop is not confirmed. The same goes for a transcript that stops
  short of the agent's last message. The transcript is read at the turn end at
  which the list no longer shows the agent: a runtime that wrote it
  later than that would hide work done after a blocked stop. Another
  session starting
  never closes a Run. So a background Run that is still pending when its
  session is cleared is not confirmed by a session that follows under a
  new id: its record is closed as `unknown`, by `metaensemble reconcile`
  or at the horizon.
- **A token figure is the whole Run only when the transcript shows it
  is.** A Run's figures are read from the subagent's own transcript, once
  per message. The usage a dispatch result carries covers its final
  request only (documented, and observed on Claude Code 2.1.336 and
  2.1.337: for a Run of three requests it equals the third). It names
  no request, and two requests can have the same counts, so its counts
  never show that the transcript holds that request. The figure is
  therefore labelled `transcript`, the whole Run, only when the Run was
  seen to end, the transcript itself shows the agent's last message,
  and the result, where it reports usage, reports the same figures as
  that message. A result that reports other figures shows that the
  transcript's last message is not the final request, or not all of it.
  In every other case the figure is a floor, and is marked as one
  wherever it is shown: `transcript_partial` when the transcript stops
  short of the last message or the result contradicts it, and
  `result_last_request` when there is no transcript and the final
  request is all that is known. A Run whose end was not seen always has
  a floor. In each foreground dispatch where this was looked at (on
  2.1.336 and 2.1.337, a handful in all), the transcript already held
  the last message when the result arrived, and the result's usage
  equalled that message's. A handful of observations does not show how
  often that holds.
  On a runtime that writes the transcript later, more Runs will carry
  a floor.
- **Not everything the design allows for was observed.** The event
  order, the fields, and the transcript layout were observed on Claude
  Code 2.1.334 and 2.1.337 in non-interactive (print) mode. A stop that
  another hook blocks was observed on 2.1.337, for a dispatch the
  session waited on and for a background one: the agent's transcript
  goes on with what the hook told it, and a second stop follows. So was
  a background agent that its session stops while it works (the
  TaskStop tool), with and without a blocked stop before: no stop event
  follows, and the list no longer shows the agent. The
  `SubagentHandback` event, and a SessionEnd caused by `/clear` or a
  resume, are handled as the runtime's documentation describes them and
  are covered by tests with payloads of that shape, but were not
  observed live. Neither were interactive mode, a result that arrives before
  the transcript holds the agent's last message, a runtime listing an
  agent as running in the moment after its final stop, or a list that
  names an agent by another id than the hooks know. The documentation says a subagent that
  hands its report back returns a short note in its place; the hooks
  take the handed-back report, from the hook event or from the agent's
  own transcript.

### Runs recorded before 0.4.0

Runs written by earlier versions are kept exactly as they were written
and are not corrected. The framework and runtime versions that wrote
them were not recorded. For those rows: an outcome of `ok` is what was
read from the agent's last message and no check verified it; an end time
may be the moment of a stop that did not end the Run; token and tool
counts were read from the transcript and may count one message several
times; and a Run recorded as `interrupted` may have gone on to finish.
They are the rows with no `writer_version`, and `metaensemble migrate`
lists them in `<project>/.metaensemble/legacy-runs.json`.

### What the gates do and do not do

The cost gate judges a dispatch before it starts, and the deliverable
check judges what a finished Run delivered. Each brings a matter to the
Principal with four options, and the Ledger records the choice. Eight
limits follow.

- **A decision's record does not say who entered it.** It says that a
  choice was entered, when, and what the gate had said. The Coordinator
  enters it on the Principal's word, and nothing in the record tells a
  choice the Principal made from one the Coordinator entered unasked.
  The Principal is shown which decision let a held dispatch through
  each time one starts, and `metaensemble ledger decisions` lists every
  choice.
- **An approval is narrow, and it does not expire.** Option 1 lets one
  dispatch through: the same session, Role, prompt, call parameters
  (other than the `description`) and Manifest as the one that was held,
  on the grounds the Principal was shown. It is used once. Until then
  it stands for as long as the session does, unless another choice is
  recorded for the same id.
- **The cost gate judges dispatches, not commands.** It does not see
  what an Executor goes on to run. A dispatch is held as irreversible
  when its Manifest says so, or when its instructions match the list in
  `budgets.yaml`. A match is a reason to ask and not proof: a dispatch
  that mentions `git push` in order to forbid it is held too, and one
  that asks for the same thing in other words is not.
- **A flagged dispatch has already started** when the Principal reads
  its notice. Only a held dispatch waits for a choice.
- **Peer review of irreversible work is a rule of the Coordinator's
  protocol.** No hook checks that a review took place.
- **A new pattern is a Role with a Manifest's `task` name.** With the
  default settings it is held until that pair has succeeded twice, and
  flagged the time after. A project that gives each piece of work a
  task name of its own is asked at almost every Manifest dispatch.
  `treat_first_run_of_pattern_as_block: false` in `budgets.yaml`
  switches this off.
- **The verdict on a background Run is given once, to the Principal.**
  It closes the summary of the turn the Run is recorded in, and the
  Coordinator is not given it. It stays on the Run's row, and a choice
  can be recorded for it later.
- **A gate that fails does not hold.** If the hook fails while it judges
  a dispatch, the dispatch proceeds, the Principal is told that the
  cost gate was unavailable, and the failure is written to the
  project's hook error log. An approval that cannot be read is no
  approval: that dispatch stays held.

A held dispatch approved and sent again, the notice of a flagged
dispatch, and the verdict on a flagged Deliverable (for a dispatch the
session waited on, and for one that ran in the background) were each
observed on Claude Code 2.1.337 in non-interactive (print) mode, with
the model entering the choice it was told to enter. A person choosing
at the keyboard was not observed.

### Slash-command protocol enforcement

The PreToolUse hook is the enforceable line for protocol violations
(`/dispatch --fanout 1`, malformed markers). The Markdown slash
command file is *advisory*: it tells the Coordinator what to do, but
the Coordinator is a model and can deviate. The PreToolUse guard
catches the case where the model issues the dispatch anyway. A
third-line defense (a runtime-level pre-model argument validator)
would close the remaining gap; this release does not include
it because the runtime does not expose the necessary hook.

### Eval budget (D-5, D-8, D-9)

The harness reports `pass@budget`, `quality_per_1k_tokens`, and
`orchestration_overhead_ratio`. Full-tier release gates now have
numerical thresholds:

- **D-8 orchestration overhead**: `MM_full` and ablation cells must stay
  at or below `2.0x` the best-prompt single-agent baseline (`B4`).
- **D-9 failed-run waste**: failed and budget-exceeded runs must account
  for no more than `10%` of total evaluated tokens.

Replay still gates harness mechanics only; smoke remains a live pipeline
preflight. These thresholds apply to the full tier once the required live
fixtures and baseline cells are present in the run.

## Operating constraints

- **Platform**: Tested on macOS 27.0 (Darwin 27.0). On Linux only the
  test suite is run (CI matrix: Python 3.10, 3.11, 3.12, 3.13). Windows
  is not currently exercised.
- **Runtime**: Requires Claude Code with the PreToolUse, PostToolUse,
  SessionStart, SubagentStop and Stop hook events. Tested on Claude Code
  2.1.337 (the event order and fields were also observed on 2.1.334).
  Support is decided by what an event carries, not by the
  version number: on a version that was not tested the hooks behave the
  same way, and a version is never refused or recorded more cautiously
  only because it is new. Where a field or an event is missing the hooks
  do less and never guess. Without SubagentStart a standing Executor is
  not handed its history. Without the `background_tasks` list, with
  an entry on it that carries no id, or for an agent the list has never
  shown, no stop is confirmed, and a
  background Run is written when its session ends, as `unknown` or
  `interrupted`. The same goes for a background launch that names no
  agent. Without a transcript of the agent's own that the hooks can
  read, no stop is confirmed either, and the Run is written as
  `unknown`, with its report, when the list no longer shows the agent. Without SessionEnd as well, its record is
  closed as `unknown` at the first session start after the horizon
  (seven days), or when the Principal runs `metaensemble reconcile`. Without `status`
  on an Agent result the result is treated as delivered. Without an id
  on the dispatch result it is matched only to the single dispatch that
  fits. `metaensemble doctor` (`C17`) reports the runtime version
  recorded on your Runs.
- **Upgrading**: after installing a new version, run `metaensemble
  user-setup` again so the vendored runtime, the launcher and the hook
  registrations match it, then `metaensemble migrate` in each project
  adopted with a version before 0.4.0. Version 0.3.0 cannot read a
  migrated Ledger; `metaensemble migrate --rollback` restores the
  earlier shape.
- **Concurrency**: Several sessions in one project on one machine are
  handled: each session settles only its own Runs, pending records are
  written atomically, and a Run is inserted once whichever hook reaches
  it first. This is tested at the hook level and has not been
  load-tested. One project's Ledger shared between machines is not
  supported.
- **Local storage**: The Ledger is one SQLite database under
  `<project>/.metaensemble/state/`. Measured size is between 1.4 and
  4.4 KiB per Run, depending on how much the deliverable check stored
  (PERFORMANCE.md §5.1). Reports are files under the project's report
  root, one per Run that delivered one. A plain copy of the database
  file can miss committed Runs; `metaensemble backup` takes a checked
  snapshot.

## Risks

| Risk | Mitigation |
|---|---|
| The Principal misreads an uncalibrated model label as authoritative. | This system card and the failure-mode catalog name the limitation. Domain-specific confidence claims require an independently labeled calibration set. |
| A reported success is read as a verified one. | The two are separate fields. Every command prints `ok (reported)` or `ok (verified)`, and the Coordinator's protocol tells it to relay the difference. |
| Pending Runs accumulate after a crash. | Session start reports how many are unresolved and how old the oldest is. Their records are closed as `unknown`, keeping the report of their last stop when they had one, at the first session start after the horizon, or at once with `metaensemble reconcile`. A record the Ledger refuses is quarantined under `pending/quarantine/` instead of failing every later hook, and `metaensemble doctor` (`C13`) lists it. |
| A Run that did complete is recorded as `unknown`. | By design, when nothing confirmed its stop: the session ended first, the runtime sent no list or never showed the agent on it, the agent's own transcript did not end at that stop or could not be read, or the record was closed by a person or at the horizon. The report and what it reported are kept and shown (`unknown (reported ok)`), and the row says which observation closed it. Recording a completion from a report alone would state something that was not observed. |
| A choice is entered at a gate that the Principal did not make. | The record of a decision shows that a choice was entered and when, not who entered it: the Coordinator enters it on the Principal's word. Each time a held dispatch starts on a recorded choice the Principal is shown which one, `standup` counts the day's decisions, and `metaensemble ledger decisions` lists them with what the gate had said. |
| The verdict on a Deliverable is missed. | After a dispatch the session waited on, the verdict and its four options go to the Principal and to the Coordinator. For a Run that ran in the background they close the summary of the turn the Run is recorded in, once, and the Coordinator is not given them. The verdict stays on the Run's row: every command shows such a Run as `ok (reported; checks found problems)`, and a choice can be recorded for it later with `metaensemble decide`. |
| Work that cannot be undone is done without the Principal being asked. | The cost gate holds a dispatch whose Manifest declares the work irreversible, or whose instructions match the project's list. It judges dispatches. It does not see the commands an Executor goes on to run, so a dispatch that says nothing of the kind is not held on this ground; the runtime's own permission settings govern single commands. |
| A token total is read as exact when part of it is a floor. | Each Run's figure says what it is (`tokens_source`). The commands mark a floor with `≥` and an estimate with `~`, and a total that holds either says how many. The summaries at session start and at the end of a turn say so on a line of their own. |
| A copied or moved project is acted on without the Principal adopting it. | An adoption counts only in the folder the Principal's own list names for it. A copy and a moved project are inert until `metaensemble adopt` is run there, and session start says why. |
| Python quality runners are absent in the Principal's environment. | An axis whose tool is missing is recorded as `not_run` with the reason, the Run is at best `partial`, and the summary names the axes that did not run. The default install profile `[test]` includes the runners. |
| A project adopted with an earlier version stops being recorded after an upgrade. | By design, until it is migrated: the Ledger is not changed without a snapshot. Session start says so in that project, `metaensemble doctor` (`C4`, `C14`) and `metaensemble projects` list such projects, and `metaensemble migrate` moves them. |
| A copy of the Ledger loses Runs, or a migration damages it. | `metaensemble backup` and `migrate` snapshot through SQLite's backup interface, compare the snapshot with the Ledger table by table, and restore it in a scratch folder before relying on it. A migration that cannot finish puts the snapshot back. |
| A runtime update changes the order or the fields of hook events. | A Run whose events do not carry what the hooks read is recorded as `unknown`. `metaensemble doctor` (`C17`) shows the runtime version behind recent Runs against the tested version. |
| Schema migrations conflict with a third-party tool reading the SQLite file directly. | The 001–004 migrations are documented; a migration adds columns and the `decisions` table and keeps every existing value. A reader written against the 0.3.0 shape has to tolerate both. |

## Reporting issues

File issues on the project repository with the `system-card` label if
a stated limitation is wrong or out of date, the `security` label if
the issue is a security concern, or the default label otherwise.
