# Glossary

Every MetaEnsemble primitive defined precisely, with its industry analog and where it lives on disk or in the database.

Terms are grouped by concept. Within each group, the primary term comes first, followed by closely related terms.

---

## Identity and roles

### Role
**Shape:** Markdown file with extended frontmatter. Declarative.
**Location:** `roles/<role_id>.md`
**Analog:** Kubernetes Deployment spec, IAM Role, HuggingFace model card, Job Description.

A versioned specification of a kind of cognitive worker. Names the Role's responsibilities, declares its model tier, lists allowed tools, defines its output style preferences. One Role spec produces zero or more live Executors.

A Role is a *type*, not an *instance*. `roles/backend.md` describes what a backend Executor does; it is not itself a backend Executor.

### Executor
**Shape:** Row in the `executors` table.
**Location:** SQLite at `.metaensemble/state/department.db`.
**Analog:** Spark Executor, Kubernetes Pod, MLflow run with stable ID, OpenTelemetry trace.

A live, addressable instance of a Role. Has a UUIDv7 canonical ID and a short alias (`arch-7b3`) for typing convenience. Persists across sessions — an Executor spawned today can be relaunched next month with `/relaunch arch-7b3`.

Multiple Executors from the same Role can exist concurrently (fan-out) or serially (one Executor followed by another for the next Task).

### Principal
**Shape:** Person.
**Location:** Outside the system.
**Analog:** AWS / GCP / OAuth Principal — the entity that requests actions and assumes Roles.

The human running the system. Does not invoke Executors directly; speaks to the Coordinator via slash commands and natural language. Approves above-threshold dispatch decisions surfaced by the cost gate.

### Coordinator
**Shape:** The main agent in the active session.
**Location:** Whatever conversation the Principal is in.
**Analog:** Kafka coordinator, ZooKeeper coordinator, Cassandra coordinator, Spark Driver — the single orchestrator that dispatches workers and aggregates results.

The single agent the Principal talks to. Plans Tasks, dispatches Executors, validates Manifests, synthesizes Deliverables, queries the Ledger. Holds the routing logic via the `metaensemble-protocol` skill.

The Coordinator is not itself an Executor — it is the orchestrator that invokes Executors.

---

## Work and execution

### Task
**Shape:** Row in the `tasks` table.
**Location:** SQLite.
**Analog:** Issue, ticket, MLflow experiment, Kubernetes Job, Airflow DAG node.

A unit of work. Has a type, a status (`open` / `in_progress` / `done` / `failed`), an optional Manifest, optional dependency on a parent Task. May be served by one or many Executors across one or many Runs.

Tasks are not the same as Runs. One Task may have several Runs (retries, fan-out, consensus). One Run always belongs to exactly one Task.

### Run
**Shape:** Row in the `runs` table.
**Location:** SQLite.
**Analog:** MLflow run, span in distributed tracing, single CI job execution.

One execution attempt by one Executor for one Task. Records: the Executor, the Role version, the model, tokens in and out, the tools used, the files touched, the window bucket, start and end timestamps, the outcome, the gate's findings, and a pointer to what the Run produced.

A Run is written once, when there is evidence of how it ended (see *Evidence of an end*). Three things are kept apart on the row: what the agent reported (`reported_outcome`), what the runtime established (`runtime_outcome`), and what a check verified (`verified_state`). The headline `outcome` is `ok` or `partial` only for a Run that completed (its result was delivered, or its stop was confirmed) and whose report says as much. It is `failed` when the runtime reported a failure or a completed Run's report says so, `interrupted` when the session was seen to end and the Run had never been seen to stop, `budget_exceeded` or `recording_failed` when that cause is on record, and `unknown` when nothing showed how the Run ended, or that it has. An `ok` that no check backed is displayed as `ok (reported)`. A failed Run carries a failure reason (`cost_gate_block`, `manifest_invalid`, `timeout`, `exception`, `other`, or a sentence saying what was and was not observed).

The Ledger is the table of Runs. Every Run is append-only; corrections happen by writing a new Run that supersedes the prior one.

### Dispatch
**Shape:** Verb. Implemented as `/dispatch` slash command.
**Location:** `metaensemble/commands/dispatch.md` defines the command surface.
**Analog:** `kubectl apply`, `dbt run`, scheduling a job on a queue.

The act of launching N Executors of a given Role for a given Task. N defaults to 1. Higher N opts into fan-out, consensus, or shadow patterns explicitly.

---

## Communication and contracts

### Brief
**Shape:** JSON object described by `schemas/brief.schema.json`.
**Location:** Inline, in a dispatch prompt or in an Executor's answer. Nothing persists Briefs. The `brief_in_path` / `brief_out_path` columns on the `runs` table are not written by any hook, and `<project>/.metaensemble/briefs/` is created empty.
**Analog:** gRPC request, OpenAPI request body, typed RPC payload.

An optional, terse message format for output that another Executor will consume. Carries: Executor IDs (from / to), Task ID, context (prior Run IDs, file pointers), expected output shape, model tier, budget. The Coordinator asks for one by naming the `wire` output style in the dispatch prompt.

A Brief is a convention, not a mechanism. The schema and a validator function (`validate_brief`) ship; no hook, command or skill step calls the validator, and no Run records a Brief. Handoffs that must hold are carried by the Manifest, which is validated before the dispatch runs, and by the Deliverable.

### Manifest
**Shape:** YAML file validated against `schemas/manifest.schema.yaml`.
**Location:** `.metaensemble/manifests/<manifest_id>.yaml`
**Analog:** dbt manifest, OpenAPI contract, dataset card, Parquet schema.

A handoff contract between Executors or between phases of a Task. Lists: typed file pointers (path + line range + role), expected deliverables (with structural assertions like `must_export`, `coverage`), model tier, budget, acceptance criteria.

A Manifest replaces what other systems do as free-form prose context-injection. The receiving Executor reads only the Manifest, never re-searches.

### Deliverable
**Shape:** Markdown file. Full English prose. No compression.
**Location:** `<report_root>/<category>/<name>-<date>.md` per category convention. The `report_root` is read from the project's `install-decisions.yaml`: `.metaensemble/reports` for greenfield projects (machine-local, ignored), or an existing convention such as `.claude/reports` when inspection detected one.
**Analog:** Pull request description, ML experiment report, design doc.

The human-readable output of a Run. Targeted at the Principal and at institutional memory. Linked from the Run row in the Ledger; surfaced through the Registry.

When an Executor does not write a Deliverable of its own, the report it delivered is saved at `<report_root>/runs/<run_id>.md`, so every Run that produced output points at it. That saved record is what a later dispatch of the same Executor is pointed to, and what `/relaunch` reads.

---

## State and observability

### Ledger
**Shape:** One SQLite database (`runs`, `executors`, `tasks`, `roles`), in write-ahead-log mode.
**Location:** `.metaensemble/state/department.db`
**Analog:** MLflow tracking, event log, audit trail.

The append-only record of every Run. A Run row is inserted once and never updated. SQLite serves the queries (`/ledger recent`, `/standup`, the MCP server).

There is one store. Versions before 0.4.0 also appended each Run to `state/runs.jsonl`; nothing ever read that file back, and it is no longer written. To protect the Ledger use a *Snapshot*. To read the Runs somewhere else, `metaensemble ledger export` writes them as JSON lines.

The Ledger records dispatched Runs, and only those: work continued inside a resumed session stamps no new rows, so an Executor's trail bounds its dispatch history rather than its total activity. Commits, Manifests, and Deliverables carry the record of non-dispatched work.

### Snapshot
**Shape:** Folder under `<project>/.metaensemble/snapshots/<timestamp>-<reason>/` holding `department.db`, the pending-Run records, and `snapshot.json`.
**Analog:** `pg_dump` with a verified restore, a database backup taken through the engine and not the filesystem.

A checked copy of the Ledger, taken with `metaensemble backup` and by `metaensemble migrate` before it changes anything. It goes through SQLite's own backup interface, because a committed Run can sit in the write-ahead log and not yet in the main file, and a plain file copy would silently lose it. Each snapshot is compared with the Ledger table by table and restored into a scratch folder before it is reported as taken. `metaensemble restore <snapshot>` puts one back; what is there at that moment is snapshotted first, so a restore can itself be undone.

### Registry
**Shape:** Logical view assembled from `executors`, `tasks`, and recent `runs`.
**Location:** Computed from SQLite on demand; surfaced via `/executors`, `/standup`.
**Analog:** Service mesh control-plane view, Kubernetes `kubectl get pods`.

The current-state snapshot. Lists live Executors (status, last seen, last Run), open Tasks, dependencies, recent Deliverables. The Registry is what `/standup` renders.

The Registry is computed, not stored separately. The Ledger and the `executors` / `tasks` tables are the source of truth.

---

## Lifecycle and runtime

### Hook
**Shape:** Python script, no model calls.
**Location:** `metaensemble/hooks/`
**Analog:** Kubernetes admission controller, CI lifecycle script, git hook.

Code that fires on an agent runtime lifecycle event (SessionStart, PreToolUse, PostToolUse, PostToolUseFailure, SubagentStart, SubagentStop, Stop, SessionEnd). Hooks enforce schemas, record Runs, check budgets, hand a standing Executor its history, render summaries. They do not call models. They do not block on network I/O. A hook acts only for an adopted project (see *Adoption record*); anywhere else it answers "continue" and writes nothing.

### Window
**Shape:** A 5-hour rolling token allocation imposed by the agent runtime's subscription tier.
**Location:** Tracked by `window_id` on every Run; queried via the `/limits` command.
**Analog:** API rate-limit window, SLO error budget, monthly cap.

The fundamental scarce resource. MetaEnsemble's PreToolUse hook reads the live window state and enforces run-size warnings as a percentage of total window capacity, plus separate headroom warnings when the remaining window percentage gets low.

### Cost gate
**Shape:** Logic implemented in the PreToolUse hook plus configuration in `~/.metaensemble/budgets.yaml`. Authoritative capacity comes from the runtime's `rate_limits` feed (see *Runtime rate-limit feed* below).
**Location:** `metaensemble/hooks/pre_task.py`, `metaensemble/lib/cost_gate.py`, `~/.metaensemble/budgets.yaml`
**Analog:** SRE error-budget gate, AWS Budget alarms, K8s admission webhook.

A two-axis escalation pattern (auto / notify / block) on every dispatch. *Axis 1 — run size* compares the dispatch's estimated tokens to the window capacity. *Axis 2 — window headroom* compares the remaining percentage of the window to a warn and a block threshold. The final state is the worst of the two axes. Irreversible work and novel Manifest patterns are independent hard-blocks on top: a Manifest declares irreversible work with `constraints.irreversible: true`, or the dispatch's instructions match the project's `irreversible_actions` list, and a pattern (a Role with a Manifest `task` name) stops being novel by finishing successfully. A held dispatch proceeds when the Principal chooses option 1 (see *Decision*). The Coordinator checks the window state proactively before composing a dispatch and brings the Principal in *before* invoking Agent when an escalation is likely, so the Principal sees plain-English options rather than a hook-error rendering. See ARCHITECTURE §9.

### Runtime rate-limit feed
**Shape:** JSON payload Claude Code v2.1.80+ pipes to the configured statusline script on every refresh.
**Location:** Captured by `metaensemble/statusline/me_status.py` to `~/.metaensemble/state/runtime-rate-limits.json`; read by `metaensemble.lib.native_state`.
**Analog:** Anthropic API rate-limit response headers, made available at the runtime layer.

The runtime's own view of the user's plan limits — 5-hour and 7-day window `used_percentage`, `resets_at`. The cost gate consults this feed as the authoritative source of window state, deriving capacity from `observed_burn / (used_percentage / 100)` rather than asking the user to configure their plan's cap by hand. When the feed is stale (older than 5 minutes) or absent, the cost gate falls back to the manual `window_capacity_tokens` setting and `/limits` and `/standup` surface the uncertainty explicitly rather than fabricating a percentage.

### Dispatch fan-out, consensus, shadow
**Shape:** Multi-instance dispatch patterns. See [ARCHITECTURE.md §12](./ARCHITECTURE.md#12-multi-instance-patterns).
**Analog:** Map-reduce (fan-out), Paxos voting (consensus), shadow deployment (shadow).

Three opt-in patterns for launching multiple Executors from one Role. Each produces multiple Runs sharing a `parent_task_id` and lineage in the `parent_executor_id` field.

---

## Portability

### Core
**Shape:** Directory inside the MetaEnsemble repo.
**Location:** `metaensemble/`
**Analog:** Kustomize base, dbt package, npm library.

Project-agnostic substrate. Contains schemas, hooks, library code, base Roles, slash commands. Ships with MetaEnsemble. Receives no project-specific knowledge — that lives in the Project layer.

### User layer
**Shape:** Directory in the engineer's home.
**Location:** `~/.metaensemble/`
**Analog:** VSCode user settings, dbt profiles directory, `~/.aws/config`.

Per-engineer overrides: budget thresholds, personal slash commands, model-tier preferences. Optional. Merges between Core and Project.

### Project layer
**Shape:** Directory inside any project that adopts MetaEnsemble.
**Location:** `<project>/.metaensemble/`
**Analog:** VSCode workspace settings, project `.dbt/`, in-repo `.github/`.

Project-specific Roles, Manifests, skills, starter packs. Wins on conflicts with User and Core. This is where domain knowledge lives.

### Adoption record
**Shape:** JSON file: `schema`, `adopted_at`, `framework_version`, `adoption_id`.
**Location:** `<project>/.metaensemble/adoption.json`
**Analog:** `.git/` marking a repository root, a workspace file.

What makes a folder a project. `metaensemble adopt` (or `init`) writes it, `metaensemble migrate` writes it for a project adopted with an earlier version, and `metaensemble unadopt` removes it. Nothing else counts: a `state/` folder alone is not adoption. The home directory and the filesystem root can never be adopted.

A record counts only if it was made on this machine, for this folder. Each adoption is also noted in the user's own list at `~/.metaensemble/adopted-projects.json`, together with the folder it was made in. A record that is not on the list is not acted on, and neither is a record found in any folder but the one the list names. So a cloned repository that ships its own `adoption.json`, a project folder copied from another machine, a copy of an adopted project, and an adopted project that was moved or renamed are all inert until the user runs `metaensemble adopt` there. Adoption is a decision to trust the folder's `.metaensemble/`. A folder cannot make that decision for itself, and it does not travel with a copied file.

Running `adopt` in such a folder adopts that folder. A moved project keeps its record and the list is updated with where it is. A copy of a project that is still adopted where it was gets a record of its own, and the original keeps its adoption.

Every hook and command finds its project by one rule, in this order: a project named in the dispatch prompt (`[project: /path]`), if it is adopted; a state directory named in `METAENSEMBLE_STATE_DIR`; the nearest adopted folder at or above the working directory (for a linked git worktree, the main checkout, when the project's own git data names the worktree); the nearest adopted folder at or above the folder the session started in. With none of these, no project state is created or changed. A session in a subfolder of a project therefore records into the project, and a session in a folder nobody adopted records nothing.

### `metaensemble migrate`
**Shape:** CLI command. `metaensemble migrate [project] [--dry-run | --rollback]`.
**Analog:** `alembic upgrade` with a backup first, `brew migrate`.

Moves a project adopted with a version before 0.4.0 to this one. It reports what it finds before changing anything (`--dry-run` stops there), takes a *Snapshot* of the Ledger, brings the tables up to date, checks that every value the Ledger held is still there, writes the *Adoption record* and an inventory of the Runs recorded so far (`legacy-runs.json`), and removes dispatch markers that no longer mean anything. Each step is journaled: an interrupted run is picked up where it stopped, and if the tables cannot be brought up to date the snapshot is put back. A second run changes nothing. `--rollback` restores the snapshot and removes what the migration added. State folders in places that never adopted the framework are reported and never changed.

### `metaensemble init`
**Shape:** CLI bootstrap command.
**Analog:** `dbt init`, `npx create-next-app`, `cargo new --lib`.

Creates the `<project>/.metaensemble/` skeleton. The optional `--pack <name>` flag is accepted only to explain that starter packs (`ml`, `web`, `data`) are reserved for a future release; it does not pre-fill Roles yet. The same skeleton is also created idempotently by `metaensemble adopt`, so explicit init is optional.

### `metaensemble doctor`
**Shape:** CLI diagnostic command.
**Analog:** `npm doctor`, `brew doctor`, `git fsck`.

Seventeen checks the user runs after install (or whenever something feels off); `C1` and `C6` are legacy and return `SKIP`. The active fifteen validate that the hook commands in `~/.claude/settings.json` resolve to existing scripts and include every registration this version expects (`C2`), that the JSON schemas compile (`C3`), that the project is adopted and its Ledger initialized, pointing a project from an earlier version at `metaensemble migrate` (`C4`), that the hook error log shows no recent recurring errors (`C5`), that the runtime's rate-limit feed is wired up and freshly captured (`C7`), that slash commands are not duplicated across `~/.claude/commands/` and `~/.claude/commands/metaensemble/` (`C8`), that the vendored runtime at `~/.metaensemble/runtime/` is a valid symlink into a version dir with a verifying MANIFEST and an executable runner (`C9`), that no recent recording failed and no recent Run was closed with nothing showing how it ended (`C10`), that no duplicate files sit across the MetaEnsemble catalogs (`C11`), that the pinned interpreter's install topology is sound (`C12`), that no quarantined or long-pending sidecars need attention (`C13`), that no state folder sits in a place that never adopted the framework and no project is waiting to be migrated (`C14`, reported only), that the launcher runs the installed version from any folder (`C15`), that no dispatch markers from earlier versions are left (`C16`), and which runtime version the recorded Runs came from, against the versions this release was tested on (`C17`). The project checks answer for the adopted project the current folder belongs to, so they give the same answer from a subfolder. The `--fix` flag applies safe remediations.

### Survey decisions
**Shape:** YAML file at `<project>/.metaensemble/install-decisions.yaml`.
**Analog:** dbt project file, Helm values, Kustomize patches.

The user's editable choice surface for per-agent and per-Role handling. Every agent the inspection finds gets one entry — `name`, `kind` (one of `collision`, `user_unique`, `curated_relevant`, `curated_optional`), `action` (one of seven actions scoped by kind), and a `recommendation` comment. The installer reads this file and honors every choice. Nothing the user authored is silently converted; the default for every collision is to keep the user's agent.

The file also records the project's `report_root` and its **memory surfaces** — the runtime memory files detected at adoption (`CLAUDE.md`, `.claude/CLAUDE.md`, `CLAUDE.local.md`), each as `{path, scope: project}`. Manifest scaffolds pre-fill `context.files` with one `{path, role: memory}` pointer per surface, so Executors are handed the project's existing memory rather than re-discovering it (or MetaEnsemble rebuilding a memory store alongside the runtime's).

### Agent shim
**Shape:** Markdown file at `~/.claude/agents/<name>.md` left by the installer.
**Analog:** Linker stub, façade pattern.

When an agent is converted (action `take_ours` or `convert`), the installer writes a thin shim at the original path so the agent runtime's `Agent(subagent_type="<name>")` keeps resolving. The shim mirrors the original agent's frontmatter (name/description/tools/model) and has a body noting that the full spec lives at the corresponding Role file and that `/dispatch` is the richer dispatch path.

### Runner (`me-run`)
**Shape:** Shell script at `~/.metaensemble/runtime/bin/me-run`, generated atomically inside a versioned runtime directory under `~/.metaensemble/runtime-versions/<id>/bin/me-run`.
**Analog:** Console-script wrapper, `npx`-style launcher.

Invocation path for the `metaensemble` CLI from hooks and slash commands. Pins one absolute Python interpreter (shell-quoted via `shlex.quote`, so paths with spaces are safe) and runs the `metaensemble` CLI with the session's folder kept off Python's import path. A plain `python -m` looks in the current folder first, so a session started in a folder that holds a `metaensemble` package would run that copy; the runner always runs the installed version. Generated by `metaensemble user-setup` as part of the atomic vendor step — written into a new `~/.metaensemble/runtime-versions/<id>/` directory along with the rest of the runtime assets, MANIFEST-verified, then exposed via `os.replace` of the `~/.metaensemble/runtime` symlink. Re-running `user-setup` always re-vendors (so `pip install --upgrade metaensemble` never leaves stale assets in front of the runner); the GC keeps the last two valid versions plus whatever the symlink currently points at.

### BLOCK sentinel
**Shape:** JSON file at `<project>/.metaensemble/state/blocks/<session>-<ts>.json`.
**Analog:** Outbox pattern, sidecar file.

Persisted record of a cost-gate BLOCK decision. Carries `reason`, `estimated_tokens`, `estimated_pct_of_window`, `manifest_id`, `state` (`block`), the four structured options (`approve at current tier`, `drop tier and retry`, `split into smaller Manifests`, `send the Manifest back for revision`), `default: paused`, and what a later choice is matched by: `run_id` (the id the dispatch's Run will carry), `causes` (each ground it is held on), `role_id`, and fingerprints of the prompt, the call's other parameters and the Manifest file. A record whose dispatch went ahead on the Principal's choice is moved to `blocks/used/`. The primary delivery channel is the runtime's native permission surface — the block emits `hookSpecificOutput.permissionDecision: "deny"` with the full decision surface as the reason, so the options reach the Coordinator inline. The sentinel remains the machine-readable record and the recovery path when a runtime's denial rendering loses the text.

### NOTIFY sentinel
**Shape:** JSON file at `<project>/.metaensemble/state/notifies/<session>-<ts>.json`.
**Analog:** Same shape as the BLOCK sentinel.

Persisted record of a cost-gate NOTIFY decision. Same fields as the BLOCK sentinel with `state: notify` and `default: proceed`. The dispatch starts as the notice is shown. The Coordinator surfaces the options, and changing course means stopping the Run. Introduced in v0.1.0 alongside the grammar change that put structured options on both NOTIFY and BLOCK rather than BLOCK alone.

### Deliverable check (quality gate)
**Shape:** Evaluation of a finished Run, in `metaensemble/lib/quality_gate.py` and `metaensemble/lib/quality_runners.py`. It runs when a background agent stops, or when a foreground dispatch returns.
**Analog:** SonarQube quality gate, Snyk PR check, GitHub Advanced Security branch ruleset.

A finished Run is checked across five axes: *correctness*, *security*, *maintainability*, *complexity*, *coverage*. The files checked are the Manifest's expected deliverables when it declares any, otherwise the files the Run touched, resolved against the project root. A Run that produced no files has nothing to check, and its record says so. For Python files the built-in runners apply: pytest judged by its exit status, bandit, the ruff issue count mapped to SonarQube A–E, radon McCabe, and coverage measured by running the tests under coverage.py. For other files the same axes run through project-configured commands (`axis_commands` in `quality.yaml`, e.g. `npm test` for correctness), each reported under a distinct `<axis>:cmd` name.

Each axis reports one of four statuses: `passed`, `failed`, `not_run` (the tool is missing, there was nothing for it to check, or it could not finish) or `disabled` (turned off in `quality.yaml`). The Run's `verified_state` follows from them: `verified` only when every enabled axis ran and passed, `failed` when an axis ran and did not pass, `partial` when nothing failed and some axes did not run, `not_run` when none ran. A Run that did not finish with a reported success is recorded as not checked, with the reason. "Not run" is never reported as a pass.

Worst axis sets the gate state (AUTO / NOTIFY / BLOCK); on NOTIFY or BLOCK the Coordinator surfaces a four-option Principal surface (`accept`, `peer review`, `re-dispatch with stricter`, `split`). Thresholds anchor to industry-standard sources documented in `metaensemble/config/quality.example.yaml`.

### Decision
**Shape:** A row in the Ledger's `decisions` table, written by `metaensemble decide <id> --gate {cost|quality} --option {1..4}`.
**Analog:** A sign-off or a waiver in a change log.

What the Principal chose when a gate brought a matter to them: which gate, the Run concerned, what the gate had said, the option chosen, and whether the choice let through something the gate had held or flagged (`overrode_gate`). At the cost gate, option 1 lets a held dispatch proceed once, when it is sent again unchanged. At the quality gate, option 1 accepts a flagged Deliverable as it is. A Decision is written once and changes no Run. The record shows that a choice was entered, not who entered it: the Coordinator enters it on the Principal's word. `metaensemble ledger decisions` lists them.

### Extras (Manifest)
**Shape:** Open-shape `extras: {}` map at the top level of a Manifest.
**Analog:** `metadata` block in Kubernetes, `x-` prefixed properties in OpenAPI.

Reference material the receiving Executor consults but the contract does not verify. Examples: rationale strings, design-token tables, hero copy, KPI specifications. Anything that belongs to the typed contract (file pointers, expected deliverables, acceptance criteria, constraints, peer-review policy) goes in the typed top-level fields, not in `extras`.

### `metaensemble export-agents`
**Shape:** CLI recovery command.
**Analog:** `dbt clean`, `terraform destroy`, package-eject.

Reverse-converts MetaEnsemble Roles back into Claude Code agent files. The documented escape hatch when the install backups directory is missing or the user wants to abandon MetaEnsemble while keeping the agents that were converted into it. Mapping is mechanical (inverse of `convert_agent_to_role`); body preserved verbatim.

---

## Cross-cutting concepts

### Window budget
A specific quantity of tokens reserved for a Task or workflow, declared in the Manifest. The PreToolUse hook checks it before the dispatch starts: over the soft threshold the dispatch is flagged, and over the hard threshold it is held for the Principal. What a Run goes on to spend is recorded, not capped.

### Model tier
One of `opus`, `sonnet`, `haiku`. Declared in the Role spec; overridable per Run via Manifest constraints. Tiering is the largest single budget lever in MetaEnsemble.

### Output style
The format an Executor writes in for a given output. Two styles ship: `deliverable` (full English Markdown for human reports), which is the default, and `wire` (terse JSON, for an answer another Executor will consume). The Coordinator names the style in the dispatch prompt.

### Alias
A short, human-typeable name for an Executor. Format: `<role-prefix>-<3-hex>`, e.g. `arch-7b3`, `be-9c1`. Auto-generated at Executor creation. Unique within the registry. Stable for the Executor's lifetime.

### Lineage
The graph formed by `parent_executor_id` (Executor spawned from another) and `parent_task_id` (Task spawned from another). Lineage is how the Registry reconstructs fan-out / consensus groups.

### Continuity
What an Executor carries from one dispatch to the next. Its identity is a Ledger row, and the Ledger and the project hold what it did: each Run's outcome, how far it was verified, the files it touched, and its saved report. When a standing Executor is dispatched again, the SubagentStart hook hands it a short history of its recent Runs through the runtime's own channel for adding context to a subagent. The history carries pointers to the reports, not their contents, and is capped in size. A fresh Executor gets none. `/relaunch` renders the same history for the Coordinator.

---

## Recovery and provenance

These terms cover how a Run comes to be recorded, and the per-Run provenance that is recorded with it. Schema source of truth: `metaensemble/state/migrations/` (`002` extends the outcome constraint, `003` adds provenance columns, `004` documents the columns that keep reported, runtime and verified apart).

### Evidence of an end
**Shape:** `end_evidence`, `runtime_outcome` and `end_exact` columns on `runs`.

A Run is written to the Ledger when one of these happens, and the row says which. The first three are observations of the Run ending. The next three show that it is over, without showing how it ended. The last two are not observations of the Run at all.

- `tool_result` — the dispatch's own result arrived (a dispatch the session waited on).
- `tool_failure` — the runtime reported that the dispatch failed.
- `subagent_stop` — a background agent was seen to stop, and at a later turn end of its own session the runtime, having listed it before, no longer lists it. It has not listed it since that stop, and the agent's own transcript was read and ends at that stop: it shows the agent finished, and nothing of its work after the stop.
- `not_listed` — the runtime no longer lists a background agent, and no stop of it was confirmed: none was seen, the runtime listed the agent as running after the last one, the agent's own transcript shows it carried on after the last one, or that transcript could not be read or does not show the agent finished.
- `turn_ended` — the turn ended and no result had been recorded for a dispatch the session waited on.
- `session_end` — the session was seen to end.
- `horizon` — the record was still open when a session started after the retention horizon (seven days by default, configurable as `lifecycle.unresolved_horizon_days` in `budgets.yaml`).
- `operator` — a person closed the record with `metaensemble reconcile`.

Only two things show that a Run completed: its result was delivered, or its stop was confirmed. `runtime_outcome` is `completed` for those (`failed` when the runtime reported an error), `ended_unobserved` for the three kinds of evidence that show the Run is over, and `unknown` for the two that show nothing about it. The Ledger refuses a row that says more than its evidence.

A stop is a stop *attempt*: another hook can block it and the agent then carries on. So a stop is stored on the pending record, and what confirms it is a later turn end of the same session at which the runtime no longer lists the agent. The list counts only for an agent it has shown before, at a turn end while the agent ran or at the agent's own stop: nothing promises that the list names an agent by the id the hooks know it by, so an agent it has never shown is not taken to be gone. Nothing else confirms a stop: not another session starting, not a turn end for which the runtime sent no list, and not another session seeing the stop event (as can happen after `/clear`). A stop the runtime followed with a listing of the agent as running can no longer be confirmed, however soon the listing came; only a later stop can. Neither can a stop the agent's own transcript shows it carried on from, as it does after another hook blocked the stop: the transcript ends with something said to the agent after it had finished, or holds work stamped after the stop. A stop is confirmed only on what that transcript shows, so a stop whose transcript cannot be read, or stops short of the agent's last message, is not confirmed either. When a record is closed after a stop that was never confirmed (its session ended, the horizon passed, or a person closed it), the stop supplies the report and what the agent claimed, and nothing else. The Run is recorded as `unknown`, never as completed, and is shown with its claim beside it: `unknown (reported ok)`.

`end_exact` is 1 when `ended_ts` is the observed end, which only the first three kinds of evidence give, and 0 otherwise. What the time stands for then depends on the evidence. For `not_listed`, `turn_ended` and `session_end` it is "ended by": the runtime showed the Run was over at that moment, so it ended then or earlier. For `horizon` and `operator` it is only when the record was closed. The same row results whatever order the events are handled in. An event that arrives after the Run is written changes nothing, and a result delivered twice is never given to another dispatch.

### Reconcile (CLI command)
**Shape:** `metaensemble reconcile [--older-than-minutes N] [--dry-run]`.
**Analog:** dead-letter requeue, closing an open ticket by hand.

A person closes the records of the Runs still pending. Use it for the ones that will never produce evidence: a runtime crash, a `kill -9`. A person's word is not evidence of how a Run ended, or that it has, so every record closed this way is `unknown`, and the time written is when the record was closed. A Run that was seen to stop keeps the report of that stop and what it reported. Without this command the same happens at the first session start after a Run passes the horizon.

### Pending sidecar
**Shape:** JSON file at `<project>/.metaensemble/state/pending/<run_id>.json`.
**Analog:** Two-phase commit prepared record, outbox row awaiting confirmation.

Written by the PreToolUse hook with the executor, task, role, model tier, started_ts, window, manifest pointer, and estimated input tokens. Later events add what they observed: the runtime's agent id, a stop attempt, a handed-back report, the gate's result. A stop or a handed-back report that arrives before the Run is tied to its agent is held under `pending/unmatched/` until it is. The record is deleted when the Run is written. A record the Ledger refuses is moved to `pending/quarantine/` and logged once, so one bad record cannot fail every later hook.

### `unknown` (outcome)
**Shape:** Value of the `runs.outcome` column.

Nothing showed how the Run ended: the runtime stopped listing it and no stop of it was confirmed, the turn ended with no result recorded for a dispatch the session waited on, or its session ended after a stop that nothing confirmed. For a record closed at the horizon or by `metaensemble reconcile`, nothing showed that the Run ended at all. When the agent had reported before that, the report is kept and the outcome is shown with the claim beside it, as `unknown (reported ok)`. It is a statement about the record, not about the work. It replaces the earlier practice of recording such Runs as `interrupted`.

### `interrupted` (outcome)
**Shape:** Value of the `runs.outcome` column.

The session was seen to end, and the Run had never been seen to stop. That is all it says: the session may have stopped the Run a moment earlier, or its end may have cut the Run off. Rows written by versions before 0.4.0 used this value more widely, for any Run whose result was not recorded; some of those Runs went on to finish.

### `budget_exceeded` (outcome)
**Shape:** Value of the `runs.outcome` column.

A Run whose parent `claude --max-budget-usd` invocation exited because the budget was exhausted. Recorded only when the parent transcript holds evidence of the budget kill; otherwise the Run is `interrupted` or `unknown` like any other whose end was not observed.

### `recording_failed` (outcome)
**Shape:** Value of the `runs.outcome` column.

The result arrived and writing the Run failed. The hook log holds the error; the Run is recorded with it as the reason when it is next settled.

### `reported_outcome`, `runtime_outcome`, `verified_state`
**Shape:** TEXT columns on `runs`.

Three answers that earlier versions folded into one. `reported_outcome` is what the agent said about its own work (`ok`, `partial`, `failed`), read from the delivered report. `runtime_outcome` is what the runtime established: `completed` (a result was delivered), `failed`, `ended_unobserved`, `unknown`. `verified_state` is what the quality gate proved: `verified`, `failed`, `partial`, `not_run`. All three are NULL on a Run recorded before 0.4.0.

### `writer_version`, `runtime_version`
**Shape:** TEXT columns on `runs`.

The framework version that wrote the row and the runtime version that produced the Run. `writer_version` is NULL on every Run recorded before 0.4.0, which is how those Runs are told apart; `metaensemble migrate` lists them in `legacy-runs.json` with the cautions that apply to them.

### `tool_use_id`, `agent_id`
**Shape:** TEXT columns on `runs`.

Two ids the runtime gives a dispatch. `tool_use_id` names the dispatch call itself and is what ties a result to its Run. A result whose id matches no pending Run is never given to another one; if a Run with that id is already recorded, the result is a second delivery and is ignored. `agent_id` names the subagent the runtime ran, and is what ties its file writes, its stop and its handed-back report to the Run. It is also how a second delivery is recognized on a runtime that sends no `tool_use_id`.

### `requested_model_tier`
**Shape:** TEXT column on `runs`.

The model tier the Coordinator's Manifest declared for this Run, captured by the PreToolUse hook from `constraints.model_tier`. The companion `model` column records the runtime-observed model when transcript walking succeeds (so an explicit `claude --model haiku` invocation can be distinguished from the manifest's `sonnet` request). When the transcript walker cannot recover a runtime model, `model` falls back to the same value as `requested_model_tier`.

### `deliverable_ref` / `deliverable_ref_json`
**Shape:** TEXT column on `runs` holding a JSON document; built by `metaensemble/lib/recording.py:build_deliverable_ref`.

Structured reference to the Deliverable a Run produced. Replaces the strict `deliverable_path` contract (which required a Markdown report under `reports/`) with four honest shapes:

- `{"kind": "path",    "value": "<path>", "inferred": <bool>}` — a Markdown report path. `inferred` is true when the path came from regex over the tool response rather than from a Coordinator sentinel.
- `{"kind": "report",  "value": "<path>", "len": <total chars>, "source": "<where from>"}` — the Run's delivered report, saved under the project's report root because the Executor named no file of its own. `source` is `handback` (delivered through the hand-back tool), `result` (the dispatch result's own content) or `last_message` (the agent's last message at its stop). A handed-back report wins over the other two: what the runtime returns beside it is a short note, not the report.
- `{"kind": "summary", "value": "<first 500 chars>", "len": <total chars>}` — short text deliverable (an answer, a review summary) with a length stamp, used when the report could not be saved.
- `{"kind": "hash",    "value": "sha256:<hex>"}` — opaque deliverable (e.g. a pure code edit) digested from the touched-file set.

A Run that produced no meaningful output stores `NULL`. The Principal reads this column when they want the Ledger to be honest about what kind of artifact a Run actually produced.

### `files_touched_json` / `tool_use_json`
**Shape:** TEXT columns on `runs` holding JSON arrays; populated from the agent's own transcript (`metaensemble/lib/transcript.py`) and from the `file_event.py` hook.

`files_touched_json` is a JSON array of file paths the Executor wrote or edited during the Run; `tool_use_json` is a JSON array of `{name, count, input_tokens}` objects, one per tool the Executor invoked. A file is attributed to a Run by the runtime's agent id: a subagent's tool calls carry it, the main session's do not, so a write the Coordinator made itself is never attributed to a Run. Tool calls are counted once per tool-use id. On a runtime that sends no agent id, files are not attributed.

### `review_findings_json`
**Shape:** TEXT column on `runs` holding a JSON document.

Aggregates the quality-gate findings (same content as `quality_findings_json`) plus any peer-review verdicts on this Run, in one place. The Principal consumes this column when reviewing a Run's audit trail without joining across other tables.

### `cache_read_tokens` / `cache_create_tokens`
**Shape:** INTEGER columns on `runs`, default 0.
**Analog:** Anthropic prompt-cache hit / fill counters.

Anthropic prompt-cache read and creation tokens for the Run. Like the token counts, they are read from the agent's own transcript and counted once per message. The usage a dispatch result carries covers its final request only, so it is not used as a total. `tokens_source` says what the figures are. `transcript` is the whole Run: the Run was seen to end, the transcript shows the agent's last message, and the dispatch result, where it reports usage, reports the same figures as that message, so the transcript holds every request. The others are floors, meaning the Run used at least this much: `transcript_partial` when the transcript did not show the agent's last message, the dispatch result reported other figures than that message, or the Run's end was never seen; `result_last_request` when there was no transcript of the agent's own and the final request is all that is known. `estimate` is a guess from the length of the text, when nothing was reported. The commands mark a floor with `≥` and an estimate with `~`, and a total that holds either says so. Surfaced by `metaensemble perf` so Principals can see whether MetaEnsemble's orchestration overhead is being amortized by prompt caching.

### `orchestration_tokens`
**Shape:** INTEGER column on `runs`, default 0.

Reserved for the tokens spent on MetaEnsemble orchestration (Manifest YAML, hook payloads) separately from the Executor's output. No hook writes it yet, so it is 0 on every Run. The evaluation harness measures `orchestration_overhead_ratio` from its own accounting, not from this column.

### `metaensemble eval`
**Shape:** CLI command. Three tiers: `replay`, `smoke`, `full`.
**Analog:** `pytest --replay`, `dbt test`, ML benchmark runner (e.g. lm-eval-harness).

The evaluation harness in `evals/`. First full-tier calibration cycle shipped 2026-07-04 (`evals/reports/20260704T140844Z-full.md`). `replay` reads JSONL cassettes and costs nothing — the PR gate. `smoke` runs one seed of the classification smoke set live against Claude Code with tools disabled (no project mutation). `full` is release-gated and requires `--allow-live` plus signed-off thresholds for D-8 (orchestration-overhead ceiling) and D-9 (failed-run waste ceiling) before its results gate a "ship" decision. See `evals/README.md` and `SYSTEM-CARD.md` for the calibration caveats around the smoke fixture.
