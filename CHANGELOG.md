# Changelog

All notable changes to MetaEnsemble are recorded here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [0.4.0] — Unreleased

Makes the framework fit to adopt. It now acts only where you adopted it,
and its record says only what was observed. The cost gate's options take
effect: a dispatch it holds proceeds when you choose to let it, and the
Ledger records what you chose at a gate. The gate also holds a dispatch
that is declared irreversible or whose instructions match the project's
list, and refuses one that names a Manifest it cannot find. How work is
dispatched does not otherwise change. A project adopted with an earlier
version is moved over with `metaensemble migrate`, which snapshots the
Ledger first and can be undone.

### Upgrading

1. `pip install --upgrade metaensemble`, then `metaensemble user-setup --layout=<the one you use>`. This regenerates the launcher and registers the hooks this version adds (`SessionEnd`, `SubagentStart`, `PostToolUseFailure`, and `SubagentHandback` under `PostToolUse`).
2. In each project you adopted before: `metaensemble migrate --dry-run` to see what it would do, then `metaensemble migrate`. Until a project is migrated, nothing is recorded in it, and session start says so.
3. `metaensemble doctor`. `C4` and `C14` list anything still waiting, and `C16` reports dispatch markers the earlier version left behind (`--fix` removes the dead ones).
4. Expect the cost gate to ask where it used to stay silent, and to let through what it could never let through. A dispatch whose Manifest declares `constraints.irreversible: true`, or whose instructions mention `git push`, `rm -rf` or dropping a table, is held until you choose. A dispatch on a new Manifest pattern is held as before, and option 1 now lets it run. If you set `treat_first_run_of_pattern_as_block: false` to get past a block that nothing could lift, you can set it back. The `irreversible_actions` entries an earlier version wrote into your `budgets.yaml` never matched a dispatch. They are left as they are, and the new default entry is read alongside them; add a `Dispatch matching <regex>` line to choose your own phrases.

Version 0.3.0 cannot read a migrated Ledger. To go back, run `metaensemble migrate --rollback` in each project before reinstalling 0.3.0.

### Changed

Every change in behavior is listed here.

**Where it writes**

- **A project is a folder with an adoption record.** `adopt` and `init` write `<project>/.metaensemble/adoption.json`, and note the adoption, with the folder it was made in, in your own list at `~/.metaensemble/adopted-projects.json`. Before, the framework took whatever folder the session was in to be a project, and a `.metaensemble/state/` folder appeared wherever a session happened to run: in subfolders, in a workspace root, in the home directory.
- **Every hook and command finds its project by one rule:** a project named in the dispatch prompt; else `METAENSEMBLE_STATE_DIR`; else the nearest adopted folder at or above the working directory (for a linked git worktree, the main checkout, when the project's own git data names the worktree); else the nearest one at or above the folder the session started in. With none, no project state is created or changed. A session in a subfolder records into the project. A session in a folder nobody adopted records nothing.
- **An adoption counts only if it was made on this machine, for this folder.** A repository that ships its own `adoption.json` is not acted on until you run `metaensemble adopt` in it. Neither is a copy of a project you adopted, or a project you moved or renamed: the record has to be in the folder your list names for it. Running `adopt` there adopts that folder. A moved project keeps its record and your list is updated; a copy gets a record of its own and the original stays adopted. Session start and `doctor` say when a folder carries a record that does not count, and name the folder it was made for; `projects` lists it as `needs adopt`. Adopting is the decision to trust a folder's `.metaensemble/`, including the check commands in its `quality.yaml`.
- **The launcher keeps the session's folder off Python's import path.** The earlier launcher used `python -m`, which looks in the current folder first, so a session started inside a folder holding a `metaensemble` package ran that copy and not the installed one.
- **Dispatch markers are gone.** No marker is written under `~/.metaensemble/state/active-dispatches/`, and none is read. An Executor's file write is recognized by the runtime's agent id on the tool call and refused when it resolves outside the project. The main session's own writes are no longer restricted by that guard, and a leftover marker can no longer block another session.
- **The direct-edit guard reads only what you typed.** It refuses a direct file edit while a typed `/dispatch` is being handled and no Run is in flight. It used to scan tool output as well, so reading a file that contained the command's text could trigger it.

**What it records**

- **A Run is written once, and the row says on what grounds** (`end_evidence`). Three are observations of the Run ending: the dispatch's own result; a runtime-reported failure; a background agent's stop, once a later turn end of its own session no longer lists the agent and the agent's own transcript ends at that stop. Three show that the Run is over without showing how it ended: the runtime no longer listing an agent whose stop was not confirmed; the turn ending with no result recorded for a dispatch the session waited on; the session being seen to end. Two are not observations of the Run at all: a session starting after the retention horizon, and `metaensemble reconcile`. The same record results whatever order the events are handled in.
- **`SubagentStop` no longer writes the Run.** A stop is an attempt that another hook can block. It is stored, and what confirms it is a later turn end of the same session at which the runtime's list of work in flight, having shown the agent before, no longer does. Another session starting confirms nothing. Neither does a turn end for which the runtime sent no list, or a list that has never shown the agent: the Run then waits for its session to end.
- **Only a delivered result or a confirmed stop says a Run completed.** A stop that nothing confirmed gives the report and what the agent claimed, and nothing else. When the session ends, the horizon passes, or `reconcile` is run after such a stop, the Run is recorded as `unknown`, never as completed, and it is shown as `unknown (reported ok)`. If the runtime lists the agent as running after a stop, that stop can no longer be confirmed, however soon the listing came; a later stop can. The same goes for a stop the agent's own transcript shows it carried on from, as it does after another hook blocked the stop: the transcript ends with something said to the agent after it had finished, or holds work stamped after the stop. And for a stop whose transcript cannot be read, or stops short of the agent's last message: a stop is confirmed only on what the agent's own transcript shows. The Ledger refuses a row that says more than its evidence.
- **An end time says what it is.** It is the observed end for the first three kinds of evidence. For the next three it is "ended by": the runtime showed the Run was over at that moment, so it ended then or earlier. For the horizon and `reconcile` it is only when the record was closed.
- **A dispatch the session waits on is recorded when its result arrives.** On current Claude Code that result carries an agent id and its stop arrives first; 0.3.0 treated it as a background launch and never finalized it, so it was later swept up as `interrupted`.
- **Age is no longer evidence.** The session-start sweep that closed any pending Run older than an hour as `interrupted` is removed. A Run with no evidence stays pending and is reported at session start. Its record is closed as `unknown` at the first session start after the retention horizon (seven days by default; `lifecycle.unresolved_horizon_days` in `budgets.yaml`). The horizon is a retention setting, not a sign that the Run ended, and nothing runs on a timer.
- **New outcome `unknown`:** nothing showed how the Run ended, or, for a record closed at the horizon or by `reconcile`, that it has. `interrupted` now means only that the session was seen to end before the Run was seen to stop.
- **Reported, runtime and verified are separate columns:** `reported_outcome` (what the agent said), `runtime_outcome` (what the runtime established: `completed`, `failed`, `ended_unobserved` when it showed the Run was over and not how, `unknown` when it showed nothing), `verified_state` (what the deliverable check proved). An `ok` that no check backed is displayed as `ok (reported)` everywhere.
- **A result finds its Run by `tool_use_id`,** never by "the newest pending Run of the session", which swapped the results of two dispatches in flight. A result whose id matches no pending Run is never given to another one. Each Run keeps its `tool_use_id`, so a result delivered a second time is recognized and ignored, whatever shape it has.
- **Tokens and tool calls are counted once, and a token figure says whether it is the whole Run.** Figures come from the subagent's own transcript, counted once per message id and tool-use id. Counts used to come out two to five times too high. The usage a dispatch result carries covers its final request only and names no request, so it is not used as a total, and its counts never show that a transcript holds every request. They can only show that it does not. `tokens_source` says what a figure is: `transcript` is the whole Run, used only when the Run was seen to end, the transcript shows the agent's last message, and the dispatch result, where it reports usage, reports the same figures as that message; `transcript_partial` and `result_last_request` are floors (the Run used at least this much); `estimate` is a guess from the length of the text. `/ledger`, `/standup`, `/limits`, `perf` and `stats` mark a floor with `≥`, and say so beside any total that holds one. The summaries at session start and at the end of a turn say so on a line of their own.
- **The report is what was handed back.** A subagent that uses the hand-back tool returns a short note as its result and as its last message. The handed-back report is the one saved, whether the hook saw it or it is read from the subagent's transcript, and the Run says where its report came from.
- **Files are attributed by the runtime's agent id.** A write the main session made is never attributed to a Run.
- **Every Run's delivered report is saved** under `<report_root>/runs/<run_id>.md` when the Executor names no file of its own, and the Run points at it (`deliverable_ref` kind `report`). A report handed back through the hand-back tool is captured.
- **A failed dispatch is recorded as failed,** with the runtime's error, through `PostToolUseFailure`.
- **`metaensemble reconcile` closes records as `unknown`,** not `interrupted`. A person's word is not evidence of how a Run ended, or that it has. A Run that was seen to stop keeps its report and what it reported.
- **Each new row says who wrote it:** `writer_version`, `runtime_version`, `agent_id`, `session_id`, `tool_use_id`, `end_evidence`, `end_exact`.
- **"This session" in a summary means this session.** The summary at the end of a turn counts the Runs this session dispatched, their Executors, and their tokens in the current window. It used to count every Run recorded in the project in the last six hours and every token of the window's dispatched Runs, so a second session in the same project was shown the first one's work as its own. A resumed session is shown its own share when it starts again.
- **`session summary` and `standup` say "Runs recorded",** show reported and verified successes apart, and list dispatches still pending. `perf` leaves Runs whose end was not observed out of its latency figures.

**What it checks**

- **The correctness axis is judged by pytest's exit status,** not by the wording of its summary line. A failing suite is never a pass; a run that did not complete blocks; no tests collected means the axis did not run.
- **The coverage axis measures.** The suite runs under coverage.py in the same pass, so the figure belongs to this run.
- **Each axis reports `passed`, `failed`, `not_run` or `disabled`,** and the summary names the axes that did not run. A check with nothing to say no longer reads as "clear" or "all tests pass".
- **The check runs where the files are:** against the project root, with the project's own tools first. It used to look the files up from the hook's folder and could find nothing to check.
- **It covers the files the Run touched** when the Manifest declares no deliverables, and records "not checked", with the reason, for a Run it did not check.

**What it asks you, and what it keeps of your answer**

- **A dispatch the cost gate holds proceeds when you choose to let it.** The gate's first option, "Approve and proceed at current tier", had no effect: a held dispatch sent again was held again, every time, and the only way past was to edit `budgets.yaml` or reshape the Task. Now the gate gives each dispatch it holds or flags an id and ends its surface with the command that records your choice. After `metaensemble decide <id> --gate cost --option 1`, the same dispatch, sent again unchanged in the same session, starts once, and you are shown which decision let it through. A changed prompt, another model or other parameter, a changed Manifest, another Role or another session is a different dispatch and is judged afresh. The reason of a held dispatch names every ground that holds it, where before the first ground hid the others, and an approval covers the grounds it was given on: a dispatch the gate has a further ground to hold is held again and told which approval is on record and why it does not apply. One choice starts one dispatch.
- **What you choose at a gate is written to the Ledger.** A `decisions` table holds, for each choice, the gate, the Run, what the gate had said, the option chosen, and whether the choice let through something the gate had held or flagged. `metaensemble ledger decisions` lists them and `standup` counts the day's. Accepting a flagged Deliverable as it is, which the quality gate's first option has always described as "log the override", is now logged. The record shows that a choice was entered, not who entered it: the Coordinator enters it on your word.
- **A new Manifest pattern becomes familiar by running.** A dispatch naming a Manifest the Ledger had not seen was held, the surface said to pick option 1, and nothing could act on that. It never ran, so it never stopped being new: with default settings a project's first Manifest dispatch could not run at all. The `notify` stage the settings describe was never applied either. Now a pattern (a Role with a Manifest `task` name) is held until it has finished successfully `drop_to_notify_after_n_runs` times, only flagged until `drop_to_auto_after_n_runs`, and proceeds quietly after that. Only a Run recorded as `ok` counts; before, any Run did.
- **Irreversible work is held.** With default settings nothing was ever held as irreversible. The default list named single commands and file writes (`Bash matching ...`, `Write to existing files`, `any non-localhost network call`), and the gate sees dispatches, not the commands an Executor goes on to run. Now a Manifest declares it with `constraints.irreversible: true`, and the default list is a `Dispatch matching` expression checked against what a dispatch asks for: its prompt and description, and its Manifest's task and acceptance criteria. A match is a reason to ask you, not proof, and option 1 lets the dispatch proceed. The gate still does not see single commands; Claude Code's own permission settings govern those.
- **A dispatch that names a Manifest the hook cannot find is not started.** It ran as if it named none: its budget, its `irreversible` declaration and its pattern went unread, and only the hook's error log said so. Now it is refused, and the reason names the folder the Manifest belongs in.
- **An `irreversible_actions` list from an earlier version is not left without a dispatch entry.** A list made up only of the three older forms is read as if it also held the default entry. `irreversible_actions: []` matches nothing. An entry that is not a valid expression holds every dispatch and is named in the reason, so a mistyped entry is heard of at the first dispatch.
- **A gate's verdict reaches the Coordinator as well as you.** The deliverable check's verdict was shown to the person only, as one line and without its options, and the cost gate's notice likewise. Both now go to the person and to the Coordinator, with the four options and the Run's id. A Run that ran in the background is recorded when its turn ends: its verdict closes that turn's summary, with the same options and command, and the Coordinator is not given that one. The cost gate's notice no longer says a flagged dispatch will "proceed in a moment": it has started by the time the notice appears, and the notice says so.

**Continuity**

- **A standing Executor is handed its history when it is dispatched again:** its recent Runs, how each ended and how far it was verified, and where each report is. The `SubagentStart` hook adds it through the runtime's own channel. A fresh Executor gets none.
- **`relaunch` works from the recorded history** and a summary of the last report; `--full` includes the report texts.
- **The consensus helper takes the majority to be the position most reviewers hold,** not the first reviewer's. Every other position is listed with its authors, and a tie is reported as a split.

### Added

- **`metaensemble migrate [project] [--dry-run | --rollback]`.** Reports first; snapshots the Ledger and proves the snapshot restores; brings the tables up to date and checks that every value is still there; writes the adoption record and an inventory of the Runs recorded so far; removes dead dispatch markers. Journaled, so an interrupted run is picked up where it stopped; if it cannot finish, the snapshot is put back. A second run changes nothing.
- **`metaensemble backup` and `metaensemble restore`.** A snapshot goes through SQLite's backup interface, is compared with the Ledger table by table, and is restored in a scratch folder before it is reported as taken. A restore snapshots what it replaces and removes no pending Run. Both work while another process has the Ledger open for reading. If another process is in the middle of a write, they wait up to thirty seconds, then stop and leave the Ledger as it is.
- **`metaensemble decide <id> --gate {cost|quality} --option {1..4} [--note TEXT]`.** Records what you chose at a gate under the id the gate showed. It takes the start of an id when that names one dispatch only.
- **`metaensemble ledger decisions [--limit N]`.** What was chosen at the gates, newest first. A Ledger gains the `decisions` table the first time this version opens it.
- **`constraints.irreversible` in a Manifest, and `Dispatch matching <regex>` entries in `irreversible_actions`.**
- **`metaensemble ledger export [-o FILE]`.** Every Run as JSON lines. Not a backup.
- **`metaensemble doctor`: four checks.** `C14` lists state folders in places that never adopted the framework and projects waiting to be migrated, and changes nothing. `C15` checks the launcher. `C16` reports leftover dispatch markers. `C17` compares the runtime version recorded on your Runs with the tested one. `C2` names hook registrations this version adds that your settings lack, `C4` reports adoption, and the project checks answer for the project from any subfolder.
- **`metaensemble projects` statuses:** adopted, needs adopt, needs migrate, stray state, not adopted.
- **Read-only MCP server over the Ledger** (`metaensemble mcp-serve`, `metaensemble-mcp`; optional `[mcp]` extra): nine read-only tools and a `ledger://stats` resource. Run results carry the reported, runtime and verified fields, and say what each end time and each token figure is (`ended_ts_is`, `tokens_are`). Outside a project the stats say why they are empty.
- **`SessionEnd`, `SubagentStart` and `PostToolUseFailure` hooks.**

### Removed

- **The JSON-lines copy of the Ledger.** Earlier versions appended every Run to `state/runs.jsonl` and described it as a source the database could be rebuilt from. Nothing ever read it back. It is no longer written, `Ledger.replay_from_jsonl` is removed, and an existing file is left where it is. `metaensemble backup` is how the Ledger is protected.
- **The one-hour session-start sweep and the dispatch markers,** as described above.

### Fixed

- State folders created in subfolders, parent folders and the home directory.
- Dispatches whose contract was not found, and checks run against a folder where the files were not, because the project was taken from the session's current folder.
- A dispatch the session waited on never being finalized on current Claude Code.
- A background Run that was still going being recorded as `interrupted`.
- A stop that another hook blocked being recorded as the end of the Run.
- Two dispatches in flight receiving each other's results.
- Token and tool counts doubled or worse.
- The deliverable check reporting success when tests had failed or had not run.
- A leftover marker from one session blocking file writes in another.
- A stop handled before its launch was recorded losing the Run's report.
- A result delivered twice being logged as an unmatched result, or, with another dispatch waiting, recorded as that dispatch's Run.
- Another session starting in the project recording a still-running background agent as completed.
- The note a subagent returns after handing its report back being saved in place of the report.
- A dispatch the session waited on being recorded with the tokens of its last request only.
- The evaluation harness's `lint_clean` criterion changing its verdict with the linter's default rule set. It now names its rules (the ones ruff applied by default when the first calibration was graded), so a fixed workspace gets the same grade on every ruff release; a workspace with its own ruff configuration is judged by it. With ruff 0.17 the paginator fixture's untouched code failed the criterion.

### Documentation

- The README, architecture, glossary, user guide, deployment guide, performance contract, system card and security notes now describe what this version does. A Brief is described as what it is, an optional message format that nothing requires or records. Claims that the Ledger can be rebuilt from a second copy are removed.
- The cost gate is described with its four options throughout; two passages said three. The passages that called approval and overrides "reserved for a future release" say what this version does. The documents no longer say that a `git push` command or a write to an existing file is intercepted: the gate judges dispatches.
- The calibration figures are stated as measured on 0.3.0 and not re-run.
- The system card lists what was observed on the runtime and what is handled from its documentation without having been observed live.
- The security notes state that adopting a project means trusting its `.metaensemble/`, and that the deliverable check executes the project's test suite.

### Compatibility

- Tested on Claude Code 2.1.337. The event order and fields were also observed on 2.1.334. Support is decided by what an event carries, not by the version number: on another version the hooks behave the same way, and a Run whose events do not carry what the hooks read is recorded as `unknown`.
- The `mcp` dependency is capped below 2: the 2.x line moved the API the server uses.
- Ledger rows are read by the columns this version knows, so a Ledger a later version has added columns to stays readable.

---

## [0.3.0] — 2026-07-04

The calibration release: the quality-per-token wager is now a measured
result instead of an argument, and every claim surface states exactly
what the data supports.

### Added

**First full-tier calibration cycle** (closes issue #1). 320 live runs — 8 cells (B1–B4 baselines, `MM_full`, three ablations) × 8 Suite-A software tasks × 5 seeds — at a USD 0.60/run cap with `claude-sonnet-5` as executor; observed cost USD 140.55; report checked in at `evals/reports/20260704T140844Z-full.md`. Measured: acceptance-quality parity between `MM_full` and strong single-agent baselines at a 1.55× token premium on single-context tasks (D-8 PASS at 1.55× ≤ 2.0×; D-9 FAIL at 62.9% waste — the superiority claim stays unclaimable per the project's own discipline); every protocol primitive is load-bearing (ablating the Manifest collapses pass@budget 0.400 → 0.075); the full protocol more than doubles the runtime's default-subagent baseline (0.400 vs 0.175). SYSTEM-CARD, README, PERFORMANCE §4, RELEASE-CHECKLIST claim discipline, and the `metaensemble init` notice all updated to the measured statements.

**Live Suite-A evaluation machinery** (issue #1 groundwork). The eight software-engineering eval tasks now run live: `evals/fixtures/build.py` materializes two deterministic fixture repositories (`oss-fixture-paginator`, `oss-fixture-legacy`) whose single-commit SHAs are identical on every machine, and tasks a3–a8 pin the v0.2.0 release commit with every description verified true at that SHA (three tasks were reshaped where the original claims had drifted). `evals/runners/acceptance.py` grades eleven acceptance-criterion kinds with a fractional quality score; `evals/runners/suite_a.py` sandboxes each cell × task × seed into a fresh local-clone workspace, differentiates cells honestly — baselines run with `--setting-sources project,local` so the user-level MetaEnsemble hooks are excluded, MM cells run with all sources — and keeps every workspace plus a `run-manifest.jsonl` for post-hoc inspection. `metaensemble eval --tier full` gains a `--suite` flag. No calibration claim changes until the full run ships its report.

**PyPI publication via Trusted Publishing.** `.github/workflows/release.yml` publishes tagged releases to PyPI through OIDC (environment `pypi`) with no stored API token. The workflow rebuilds wheel and sdist from the tagged commit, `twine check`s them, smoke-installs the wheel into a clean venv (CLI entry point + eval replay tier), and prints SHA256 digests before uploading — pre-built `dist/` artifacts are never trusted.

---

## [0.2.0] — 2026-07-03

Brings the implementation to the level of the published article: every
capability the article claims is now true of the code. Verified by a
pre-release live test across five adopted projects (runtime re-vendor,
re-adoption, scaffold/doctor/dispatch exercises); the four issues that
live testing surfaced are fixed below.

### Added

**Deliverable check beyond Python.** `quality.yaml` gains an optional `axis_commands` block: one project-configured command per axis (correctness, security, maintainability, complexity, coverage) runs when a Manifest declares non-Python deliverables, each reported under a distinct `<axis>:cmd` name with `state_on_fail: notify|block` semantics. Commands run shell-less from the project root; a missing binary, unparseable command, or timeout skips the axis rather than inventing confidence. Pure-Python deliverable sets keep the built-in runners unchanged, and a Run with no `.py` deliverables and no configured commands is not evaluated, exactly as before.

**Memory-surface consumption.** Adoption now detects the project's runtime memory files (`CLAUDE.md`, `.claude/CLAUDE.md`, `CLAUDE.local.md`) and records them as `memory_surfaces` in `install-decisions.yaml`. `metaensemble manifest scaffold` pre-fills `context.files` with one `{path, role: memory}` pointer per surface, so Executors are handed the project's existing memory instead of re-deriving it.

**Fourth cost-gate option.** NOTIFY and BLOCK surfaces, and their persisted sentinels, now offer "Send the Manifest back for revision" alongside approve / drop tier / split.

**doctor C13 — pending sidecar hygiene.** A new check WARNs when `pending/quarantine/` holds sidecars reconcile moved aside, when `pending/*.json` outlives the 24-hour staleness threshold (the session-start sweep should have caught it), or when a pending sidecar fails to parse (reconcile can never sweep those). Each condition carries its own remediation; absent directories are OK.

**`metaensemble stats`.** A read-only, one-screen Ledger digest: total Runs and outcome mix with percentages, SQLite + JSONL footprint with the derived KiB/Run against PERFORMANCE.md §5.1's measured constant, top-5 Executors by Run count, and a Ledger-scoped current-window note. Backed by two new R1-compliant named queries (`get_outcome_counts`, `get_executor_run_counts`).

**Background and fan-out dispatch lifecycle.** A `SubagentStop` hook (`subagent_stop.py`) finalizes background-dispatched Runs, correlated strictly by the runtime `agentId` so concurrent and fan-out dispatches in one session finalize independently. `post_task.py` now detects the Agent tool's launch stub, reconciles it to the pre-task sidecar by `tool_use_id`, records an `agentId`-keyed active-dispatch marker so the subagent's file writes stay authorized, and defers finalization to `SubagentStop`. Synchronous and background dispatches share one `finalize_pending` path, so both produce identical Run records.

**Configurable report location.** `install-decisions.yaml` gains a `report_root` field. Greenfield projects default to the machine-local, ignored `.metaensemble/reports`; existing projects keep a detected convention such as `.claude/reports`. The Coordinator writes a synthesis report file only when the Manifest explicitly declares it, synthesizing in the Principal-facing response otherwise.

### Fixed

**Idempotent Run recording.** `append_run` now inserts under `ON CONFLICT(run_id) DO NOTHING` and mirrors to JSONL only on a real insert; reconcile skips any sidecar whose `run_id` is already recorded. A background Run finalized by `SubagentStop` and later swept by reconcile (or any double-finalize) records exactly one Run instead of crashing on the primary key — the failure that surfaced as `session_start` reporting `(state unavailable)`.

**Provenance no longer records phantom outputs.** A file is recorded as touched only when its Write tool result exists and did not error, and only when the path exists on disk at finalization; denied writes and paths parsed from prose are excluded and logged. Active-dispatch markers for a finalized Run are cleared across both the session and `agentId` indexes, so a completed Run can never keep a write authorized.

**CI on Python 3.10.** `test_cli.py` imported `tomllib` unconditionally; the module is stdlib only on Python 3.11+, so the 3.10 CI job failed at collection and cancelled the matrix. The test now falls back to the `tomli` backport, declared in the `[test]` extras for `python_version < '3.11'`.

**Reconcile quarantines sidecars it cannot record.** A pending sidecar whose Ledger insert raises (for example a foreign-key failure against pruned parent rows) was logged and retried on every future session start, forever. It now moves to `<state>/pending/quarantine/<run_id>.json` and logs `reconcile-sidecar-quarantined` with the destination path; `reconcile-sidecar-failed` appears only if the quarantine move itself fails.

**The test suite no longer leaks into real state.** Running pytest appended fixture-run reconcile errors to the ambient project's `.metaensemble/hooks/log.jsonl` and left test markers in the real `~/.metaensemble/state/active-dispatches/`. An autouse fixture now isolates `HOME`/`USERPROFILE` and the hook error log per test; a full-suite run leaves both surfaces byte-identical.

**Manifest scaffold re-detects every memory surface on pre-key projects** (live-test finding). `adopt` never rewrites an existing `install-decisions.yaml`, so projects adopted before the `memory_surfaces` key kept a decisions file without it — and the scaffold's fallback probed only the root `CLAUDE.md`, silently dropping `.claude/CLAUDE.md` from Manifests on exactly the projects that adopted earliest. The fallback now runs the installer's own surface detection.

**doctor C12 no longer depends on the working directory** (live-test finding). The editable-install probe inherited the caller's cwd, so from a source checkout `sys.path[0] = ''` resolved the in-tree `metaensemble.egg-info/` — which never carries `direct_url.json` — ahead of the real dist-info, reporting an editable install as non-editable. The probe now runs from a neutral directory, and the reported source path is URL-decoded.

**doctor C5 warns on recent recurrence, not lifetime volume** (live-test finding). The hook error log is append-only and never rotated, so the old ≥10-lines rule kept C5 in WARN forever once any historical noise accumulated. The verdict now keys on entries inside a 7-day window (unparseable timestamps count as recent — failing toward attention), with lifetime volume reported but not warning.

**`[task:]` markers accept semantic ids** (live-test finding). The marker regex accepted only hex after `task-`, so a Coordinator-written id like `task-livetest-020` silently failed to match and the dispatch lost its shared-Task grouping. The charset is now letters, digits, and dashes.

### Changed

**Blocks ride the native permission surface.** A blocked dispatch (cost gate, Manifest validation failure, or the fan-out/consensus guard) now emits `hookSpecificOutput.permissionDecision: "deny"` with the full decision surface as the reason, plus the legacy `decision: "block"`/`reason` pair — on exit 0, since the runtime ignores stdout JSON on non-zero exits. Under the old exit-2 contract the structured reason never reached the model and the sentinel file was the only recovery path; the denial reason now arrives inline, and the sentinel remains the machine-readable record.

**Session digest.** The Stop digest now reports "Outputs recorded" (real on-disk artifacts, rel/abs duplicates collapsed) rather than "Deliverables produced".

---

## [0.1.0] — 2026-05-25

Initial public release. MetaEnsemble ships as a project-agnostic local runtime for coordinating ensembles of cognitive agents with stable identities, typed contracts, and an append-only Ledger of every Run.

### Added

**Typed substrate.** UUIDv7 identifiers and Role-prefixed aliases for every Executor. Append-only SQLite Ledger with a JSONL mirror for replay. YAML Manifests and JSON Briefs, both schema-validated. Two output styles (`wire`, `deliverable`) co-emitted per Run so machine-to-machine traffic stays terse and human-facing output stays full English.

**Lifecycle hooks.** SessionStart, PreToolUse, PostToolUse, Write, and Stop hooks fire automatically. A two-axis cost gate (run-size and window-headroom) escalates auto → notify → block. A five-axis quality gate (correctness, security, maintainability, complexity, coverage) uses the same three-state grammar. The Reconcile module recovers stranded Runs after crashes or budget kills.

**Principal-facing surface.** Seven slash commands: `/dispatch`, `/relaunch`, `/executors`, `/standup`, `/window`, `/perf`, `/ledger`. A `metaensemble` CLI covering `setup`, `user-setup`, `adopt`, `unadopt`, `user-teardown`, `doctor`, `survey`, `reconcile`, `eval`, `relaunch`, `projects`, `export-agents`, and three manifest helpers: `manifest validate`, `manifest new-id`, `manifest scaffold`.

**Multi-instance dispatch.** Solo, fan-out, consensus, shadow, and peer-review patterns. The `N ≥ 2` requirement for multi-instance work is enforced deterministically before any Executor runs.

**Curated Roles.** Seven base Roles ship in `metaensemble/roles/`: architect, backend, frontend, code-quality, test-engineer, devops, docs. Activated by the survey based on detected project signals; per-agent decisions live in `.metaensemble/survey-decisions.yaml` and are never silently overwritten.

**Adoption flow.** `metaensemble setup` is the interactive wizard: choose a known Claude Code project, run user-level setup when needed, and adopt the selected project. `metaensemble user-setup` owns machine-level integration and vendors the runtime atomically into `~/.metaensemble/runtime/` (a symlink to a versioned directory under `~/.metaensemble/runtime-versions/<id>/`); `metaensemble adopt` owns project state. Rollback mirrors that split through `metaensemble unadopt` and `metaensemble user-teardown`, each with `--purge-state` for full cleanup. `metaensemble doctor` runs twelve diagnostic checks (C1 and C6 marked `SKIP` as legacy), with `--fix` applying safe repairs.

**Install topology check.** `metaensemble doctor` C12 reads PEP 610 `direct_url.json` from the runner's pinned Python to classify the install. `OK` for wheel installs (the runner is independent of any source tree). `WARN` for editable installs (the runner resolves `import metaensemble` back to the source tree) with a wheel-install recovery command. `FAIL` when the pinned interpreter has no `metaensemble` distribution. `metaensemble user-setup` prints the same notice on editable installs.

**Packaging (L3).** Wheel install (`pip install metaensemble`) is the supported flow. The wheel ships every asset bucket under `metaensemble/` plus the `evals/` package. `metaensemble user-setup` vendors a self-contained snapshot of the runtime into `~/.metaensemble/runtime-versions/<id>/` and atomically swaps `~/.metaensemble/runtime` to it via `os.replace`; the runner at `runtime/bin/me-run` pins one absolute Python interpreter (shell-quoted) so paths with spaces work. The vendored runtime is independent of the source: after `metaensemble setup` completes, the source clone can be deleted. Re-running `user-setup` always re-vendors (so `pip install --upgrade` cannot leave stale assets in front of the runner), and the version-dir GC keeps the last two valid versions plus the currently-linked one. A MANIFEST inside each version dir is verified before the symlink swap, so an interrupted vendor never produces a half-applied state.

**Evaluation harness.** `evals/` ships three tiers — replay (PR-gate, no API spend), smoke (one seed, live, no project mutation), full (release-gated, requires `--allow-live`). Headline metrics — `pass@budget`, `quality_per_1k_tokens`, `orchestration_overhead_ratio`, `failed_run_token_waste` — are reported with Wilson 95% confidence intervals. The shipped Suite B Somali smoke set is labelled smoke-only; calibration is a v0.2.0 deliverable.

**Documentation.** README, ARCHITECTURE, USER-GUIDE, DEPLOYMENT, PERFORMANCE, SYSTEM-CARD, SECURITY, GLOSSARY. CI matrix runs across Python 3.10–3.13.

### Migration from a pre-0.1.0 development install

Operators running a pre-L3 editable install (with `./scripts/bootstrap.sh`, a launcher at `~/.metaensemble/bin/me-run`, and the doctor `.pth` workaround) should follow this one-shot migration:

```bash
# 1. Reconcile any stranded Runs so the Ledger captures them before purge.
metaensemble reconcile --older-than-minutes 0

# 2. Reverse the project-level adoption and tear down the legacy user-level integration.
metaensemble unadopt --purge-state                 # in each adopted project
metaensemble user-teardown --purge-state           # clears ~/.metaensemble/

# 3. Replace the development install with the wheel install.
pip uninstall -y metaensemble
pip install metaensemble                            # or: pip install -e . from a clone

# 4. Re-bootstrap: vendors the new runtime, wires commands/hooks/statusline.
metaensemble setup
```

The legacy `bootstrap.sh` script and the `~/.metaensemble/bin/me-run` launcher are removed in this release; the new runner lives at `~/.metaensemble/runtime/bin/me-run` and is generated as part of the atomic vendor step inside `metaensemble user-setup`. The recovery sweep that runs at the start of every `user-setup` removes legacy launcher residue, so step 4 cleans up any leftover artifacts from the old install path. Doctor checks `C1` (`.pth file processed`) and `C6` (venv entry-point script) return `SKIP` post-migration — both targeted editable-install failure modes that the wheel install eliminates by construction.

### Known limitations

See [SYSTEM-CARD.md](./docs/SYSTEM-CARD.md) for intended use, evaluated capabilities, known limitations, and the operating constraints carried into the v0.2.0 roadmap.
