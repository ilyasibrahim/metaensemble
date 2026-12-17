# Architecture

This document explains how MetaEnsemble is built, what the data model is, how the runtime behaves at each lifecycle event, and — equally important — what MetaEnsemble is *not*.

---

## 1. Thesis

Cognitive agents are addressable services with persistent identity, typed contracts, and observable runs.

This single sentence determines every downstream decision. Identity goes in a registry. Contracts are schema-validated. Runs land in an append-only ledger. Communication patterns borrow from service mesh and typed RPC, not from file-based agent protocols or output-compression skills.

---

## 2. What MetaEnsemble is, and is not

Honesty up front: MetaEnsemble is **a layer of conventions, schemas, hooks, and skills** built on the agent runtime's existing primitives — Tasks, hooks, skills, slash commands, output styles, the permission surface (blocked dispatches ride the native PreToolUse permission decision), the memory files the runtime already loads (adoption records the project's `CLAUDE.md` surfaces in `install-decisions.yaml`, and Manifest scaffolds hand them to Executors as typed `role: memory` pointers), and the statusline telemetry feed the cost gate reads. It is not a new daemon, a new network protocol, or a literal service mesh.

What MetaEnsemble actually is:

- A **set of file conventions** that turn agent specs into versioned Roles, registry rows into addressable Executors, and reports into typed Deliverables.
- A **set of schemas** (Manifest YAML, and an optional Brief JSON format) that make handoffs validatable and point the receiver at what to read.
- A **set of hooks** that fire on session start, every Task invocation, and session end — recording state, enforcing budgets, verifying deliverables.
- A **state backend** (one SQLite database per adopted project) that gives Executors durable identity across sessions.
- A **set of slash commands** that turn the patterns above into a single-command surface for the Principal.

What MetaEnsemble is not:

- It is not a literal service mesh. There are no concurrent processes gossiping over a network.
- Executor identity is a row in the registry, not a live daemon. When you `/relaunch arch-7b3`, no process resumes; the agent runtime spawns a fresh agent with the prior Executor's recorded history and a summary of its last report loaded as context.
- Multi-instance fan-out is N parallel Task invocations choreographed by the Coordinator and recorded in the Ledger as N rows sharing a Task ID. It is not literal multithreading.
- A Brief is not transported over a wire in the network sense. It is an optional JSON payload passed between Task invocations through context, and nothing records it.
- It is not active outside a project that adopted it. The hooks are registered once per machine, and in a folder with no adoption record above it they do nothing.

The architecture is real. The runtime backing it is single-shot agent invocations made coherent through state, schemas, and hooks. This is how it can ship today on existing primitives.

---

## 3. Layers

```
┌───────────────────────────────────────────────────┐
│  Principal Layer                                  │
│  • slash commands (/dispatch, /relaunch, ...)     │
│  • standup, ledger queries                        │
└──────────────────────┬────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────┐
│  Coordination Layer                               │
│  • Coordinator (main agent)                       │
│  • metaensemble-protocol skill                        │
│  • routing, planning, synthesis                   │
└──────────────────────┬────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────┐
│  Contract Layer                                   │
│  • Manifest YAML (handoff)                        │
│  • Brief JSON (optional wire format)              │
│  • Deliverable Markdown (human output)            │
│  • Manifest validation enforced at hooks          │
└──────────────────────┬────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────┐
│  Execution Layer                                  │
│  • Executors (Tasks invoked under Role specs)     │
│  • Per-Executor model tiering                     │
│  • Output style: deliverable, or wire (Brief)     │
└──────────────────────┬────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────┐
│  State Layer                                      │
│  • SQLite Ledger (append-only, queryable)         │
│  • Saved reports, one per Run                     │
│  • Roles directory (declarative specs)            │
└──────────────────────┬────────────────────────────┘
                       │
┌──────────────────────▼────────────────────────────┐
│  Lifecycle Layer                                  │
│  • SessionStart / SessionEnd hooks                │
│  • PreToolUse / PostToolUse hooks                 │
│  • SubagentStart / SubagentStop hooks             │
│  • Stop hook                                      │
└───────────────────────────────────────────────────┘
```

Each layer depends only on the layer beneath it. The Principal never speaks to the Execution Layer directly; the Coordination Layer never reads the Lifecycle Layer's state directly — it queries the State Layer.

---

## 4. Portability — Core / User / Project

MetaEnsemble follows the standard overlay pattern (Kubernetes Kustomize, dbt profiles + projects, VSCode user-vs-workspace settings): a project-agnostic Core, with per-engineer and per-project layers stacked on top. This is what makes MetaEnsemble adoptable by any project, including but not limited to the project that authored it.

### Layers

| Layer | Location | Owns |
|---|---|---|
| **Core** | `metaensemble/` inside the MetaEnsemble repo | Schemas, hooks, library code, base Roles, slash commands. Project-agnostic. |
| **User** | `~/.metaensemble/` | Per-engineer preferences: budget thresholds, personal slash commands, model-tier overrides. Optional. |
| **Project** | `<project>/.metaensemble/` | Project-specific Roles, project Manifests, project skills, project starter packs. |

**Merge order, lowest priority to highest:** Core → User → Project. Project wins over User wins over Core. Same semantics as Kustomize overlays and VSCode workspace settings.

### Adoption

A project becomes a MetaEnsemble consumer when it is adopted:

```
metaensemble adopt   # inspects the project, applies the install decisions, writes the adoption record
metaensemble init    # the bare version: project state and the adoption record, no inspection
```

Adoption writes `<project>/.metaensemble/adoption.json`. That record, and nothing else, is what makes a folder a project. A `state/` folder alone does not, and the home directory and the filesystem root can never be adopted. `metaensemble unadopt` removes the record.

The record counts only if it was made on this machine, for this folder. Adopting also notes the adoption in the user's own list, `~/.metaensemble/adopted-projects.json`, together with the folder it was made in. A record that is not on that list is not acted on, and neither is a record found in any other folder than the one the list names. So a folder cannot adopt itself, and an adoption does not travel with a copied file: a cloned repository that committed its `.metaensemble/`, a project copied from another machine, a copy of an adopted project on this one, and an adopted project that was moved or renamed all stay inert until the user runs `metaensemble adopt` there. This matters because adopting is a decision to trust the folder's `.metaensemble/`, whose `quality.yaml` can name commands the deliverable check will run.

Running `adopt` in such a folder is always about that folder. A record this machine had not seen is recognized from then on. A project that was moved keeps its record, and the list is brought up to date with where it is. A copy of a project that is still adopted where it was gets a record of its own, so the original keeps its adoption. The folders are compared as folders, not as text: a link to the adopted folder is that folder.

The hooks are registered once per machine, so they fire in every session. Each hook and each command finds its project by one rule, in this order:

1. A project named in the dispatch prompt (`[project: /abs/path]`), if that folder is adopted.
2. A state directory named in `METAENSEMBLE_STATE_DIR`: an operator setting for tests and custom deployments, used as given.
3. The nearest adopted folder at or above the working directory. For a linked git worktree, whose `.metaensemble/` is ignored by git and so absent, the main checkout is tried. The link has to hold from both sides: the folder's `.git` file names the project, and the project's own git data names the folder back. A `.git` file alone is something any folder can carry.
4. The nearest adopted folder at or above the folder the session started in (`CLAUDE_PROJECT_DIR`).
5. None. The hook answers "continue" and creates or changes no project state.

The runtime gives a hook two folders, and both are used on purpose. The working directory moves when a shell command changes directory; the folder the session started in does not. Looking at the working directory first lets a session that moves into another adopted project work there. Falling back to the starting folder means a session that wanders into a folder nobody adopted still records where it began.

What follows from the rule:

| The session is in | What happens |
|---|---|
| The adopted root | Recorded in the project. |
| A subfolder of an adopted project | Recorded in the project. Nothing is created in the subfolder. |
| A folder above several adopted projects | Nothing is recorded, unless the dispatch names its project. |
| A git worktree of an adopted project | Recorded in the main checkout's project. |
| A folder whose `.git` file points into an adopted project that does not list it as a worktree | Nothing is recorded and nothing is created. |
| A project nested inside another | Recorded in the nearest one. |
| A folder with no adopted folder above it | Nothing is recorded and nothing is created. Plan-usage telemetry under `~/.metaensemble/` is the only thing written. |
| A folder with a state folder and no adoption record | The same: it is not a project. `metaensemble doctor` reports it. |
| A folder whose adoption record was not made on this machine | The same, and the session start says so. `metaensemble adopt` there makes this machine recognize it. |
| A copy of an adopted project, or an adopted project that was moved | The same: the record was made for another folder. The session start names that folder. `metaensemble adopt` there adopts this one. |
| A project adopted with a version before 0.4.0 | Nothing is recorded until `metaensemble migrate` is run there. The session start says so. |

A dispatched Executor may write only inside its project: a file write that carries the runtime's agent id and resolves outside the project root is refused. Two places outside the root are allowed, because a file there is not a change to any project: scratch files under the system's temporary directories (unless the project itself lives there), and the runtime's own state for this project under `~/.claude/projects/`. The main session's own writes are not restricted by this guard.

The runner that starts every hook keeps the session's folder off Python's import path, so the installed version runs wherever the session is, including inside a folder that holds a `metaensemble` package of its own.

The `--pack` option of `init` (`--pack ml`, `--pack web`, `--pack data`) follows the `dbt init` / `cargo new --lib` model of opinionated starter-pack overlays. Starter packs are reserved for a future release.

### Hard rule

Core ships zero project assumptions. No reference to any specific domain, dataset, language, or pipeline. Any Role spec that mentions a particular project's domain — a specific NLP language, a specific dataset, a specific cloud provider — lives in that project's `.metaensemble/`, never in Core.

This is the rule that prevents Core from drifting toward any one project's needs. Reviewers reject any PR that puts project knowledge into Core.

---

## 5. Data model

State lives in `.metaensemble/state/department.db`, a SQLite database in write-ahead-log mode. It is the only store.

```sql
-- Roles: declarative specs, one row per spec file in roles/
CREATE TABLE roles (
  role_id    TEXT PRIMARY KEY,        -- e.g. "backend"
  version    TEXT NOT NULL,           -- semver of the spec
  spec_path  TEXT NOT NULL,           -- roles/backend.md
  model_tier TEXT NOT NULL,           -- opus | sonnet | haiku
  created_ts TEXT NOT NULL
);

-- Executors: addressable instances, persist across sessions
CREATE TABLE executors (
  executor_id        TEXT PRIMARY KEY,  -- UUIDv7, time-sortable
  alias              TEXT UNIQUE,       -- "arch-7b3"
  role_id            TEXT NOT NULL REFERENCES roles(role_id),
  parent_executor_id TEXT REFERENCES executors(executor_id),  -- for fan-out lineage
  created_ts         TEXT NOT NULL,
  last_seen_ts       TEXT NOT NULL,
  status             TEXT NOT NULL      -- idle | active | retired
);

-- Tasks: units of work
CREATE TABLE tasks (
  task_id        TEXT PRIMARY KEY,
  task_type      TEXT NOT NULL,
  status         TEXT NOT NULL,       -- open | in_progress | done | failed
  manifest_path  TEXT,
  parent_task_id TEXT REFERENCES tasks(task_id),
  created_ts     TEXT NOT NULL
);

-- Runs: append-only execution log. A row is inserted once and never updated.
-- The schema below is the current shape (after migrations 001 to 004).
-- 002 and 004 rebuild the table via SQLite's create-copy-drop-rename pattern
-- to extend the `outcome` CHECK constraint, copying every column by name;
-- 003 and 004 add columns via additive `ALTER TABLE ADD COLUMN`. A project
-- adopted with a version before 0.4.0 is brought here by `metaensemble
-- migrate`, which snapshots the Ledger first. See PERFORMANCE.md R2.
CREATE TABLE runs (
  -- 001 columns
  run_id           TEXT PRIMARY KEY,    -- UUIDv7
  executor_id      TEXT NOT NULL REFERENCES executors(executor_id),
  task_id          TEXT NOT NULL REFERENCES tasks(task_id),
  model            TEXT NOT NULL,       -- runtime-observed model when a transcript supplied one;
                                        -- falls back to manifest-declared tier otherwise
  tokens_in        INTEGER NOT NULL,
  tokens_out       INTEGER NOT NULL,
  window_id        TEXT NOT NULL,       -- 5-hour window bucket
  started_ts       TEXT NOT NULL,
  ended_ts         TEXT NOT NULL,
  outcome          TEXT NOT NULL,       -- ok | failed | partial | interrupted | budget_exceeded
                                        -- | recording_failed | unknown
  brief_in_path    TEXT,
  brief_out_path   TEXT,
  deliverable_path TEXT,

  -- 001 backfill (added via ALTER TABLE on legacy DBs)
  failure_reason         TEXT,          -- short label; see §8 for the categorical set,
                                        -- or a sentence saying what was not observed
  quality_state          TEXT,          -- auto | notify | block | NULL when gate did not run
  quality_findings_json  TEXT,          -- compact JSON: {axes: [{name, state, findings, raw}, ...]}

  -- 003 provenance + token-economics columns
  requested_model_tier   TEXT,          -- the manifest-declared tier the Coordinator asked for
                                        -- (may differ from `model` when transcript walking sees a fallback)
  deliverable_ref_json   TEXT,          -- structured deliverable reference; see metaensemble/lib/recording.py.
                                        -- Replaces the strict path-only `deliverable_path` contract.
                                        -- Shapes: {kind:"path",value,inferred} | {kind:"report",value,len}
                                        --       | {kind:"summary",value,len} | {kind:"hash",value}
  files_touched_json     TEXT,          -- JSON array of file paths the subagent wrote/edited,
                                        -- attributed by the runtime's agent id
  tool_use_json          TEXT,          -- JSON array of {name, count, input_tokens?} per tool
                                        -- the subagent invoked, counted once per tool-use id
  review_findings_json   TEXT,          -- JSON aggregating quality-gate findings and any
                                        -- peer-review Executor verdicts on this Run
  cache_read_tokens      INTEGER NOT NULL DEFAULT 0,    -- Anthropic prompt-cache read tokens
  cache_create_tokens    INTEGER NOT NULL DEFAULT 0,    -- Anthropic prompt-cache creation tokens
  orchestration_tokens   INTEGER NOT NULL DEFAULT 0,    -- reserved; no hook writes it yet

  -- 004: what was reported, what the runtime established, what was verified
  reported_outcome       TEXT,          -- ok | partial | failed, read from the delivered report
  runtime_outcome        TEXT,          -- completed | failed | ended_unobserved | unknown (§8.1)
  verified_state         TEXT,          -- verified | failed | partial | not_run
  end_evidence           TEXT,          -- which observation closed the Run; it also says
                                        -- what ended_ts stands for (§8.1)
  end_exact              INTEGER,       -- 1: ended_ts is the observed end; 0: it is not (§8.1)
  tokens_source          TEXT,          -- transcript (the whole Run) | transcript_partial
                                        --   | result_last_request (both floors) | estimate (§8.1)
  writer_version         TEXT,          -- framework version that wrote the row
  runtime_version        TEXT,          -- runtime version that produced the Run
  agent_id               TEXT,          -- the runtime's id for the subagent
  session_id             TEXT,          -- the session that dispatched it
  tool_use_id            TEXT           -- the runtime's id for the dispatch call itself
);

-- Decisions: what the Principal chose at a gate. Append-only, like runs.
CREATE TABLE decisions (
  decision_id    TEXT PRIMARY KEY,      -- UUIDv7
  decided_ts     TEXT NOT NULL,
  gate           TEXT NOT NULL,         -- cost | quality
  run_id         TEXT NOT NULL,         -- the Run decided on. For a dispatch the cost gate
                                        -- held, the id kept for it (§9)
  option_id      INTEGER NOT NULL,      -- 1..4, as shown on the gate's surface
  choice         TEXT NOT NULL,         -- cost: proceed | drop_tier | split | revise
                                        -- quality: accept | peer_review | redispatch | split
  gate_state     TEXT NOT NULL,         -- notify | block: what the gate had said
  gate_reason    TEXT,
  overrode_gate  INTEGER NOT NULL,      -- 1: the choice let through what the gate held or flagged
  session_id     TEXT,
  task_id        TEXT,
  manifest_id    TEXT,
  role_id        TEXT,
  note           TEXT,
  writer_version TEXT
);
```

A Decision is written once, when a choice is entered with `metaensemble decide`, and a Run row is never changed by one. The Ledger refuses a Decision that no gate surface offered: an option the gate does not have, a gate that raised nothing, or an `overrode_gate` that does not follow from the choice.

Three answers are kept apart on every row written from 0.4.0 on. `reported_outcome` is what the agent said about its own work. `runtime_outcome` is what the runtime established. `verified_state` is what the quality gate proved. `outcome` remains the headline: it is `ok` only when the runtime showed that the Run completed (its result was delivered, or its stop was confirmed) and the report claims success. An `ok` that no check backed is displayed as `ok (reported)`, and a Run that was not seen to end is displayed with its claim beside it, as in `unknown (reported ok)`. Rows written by earlier versions have NULL in the 004 columns; that is how they are told apart, and `metaensemble migrate` lists them in `legacy-runs.json` with the cautions that apply.

There is one store. Versions before 0.4.0 also appended each Run to `state/runs.jsonl` and described it as a source for rebuilding the database. Nothing read that file back, so it is no longer written. Protecting the Ledger is a separate, explicit act: `metaensemble backup` takes a snapshot through SQLite's backup interface (a plain copy of the main file can miss committed Runs that are still in the write-ahead log), compares it with the Ledger table by table, and restores it into a scratch folder before reporting it as taken. `metaensemble restore` puts a snapshot back after snapshotting what is there. `metaensemble ledger export` writes the Runs as JSON lines for reading elsewhere; it holds Runs only and is not a backup.

---

## 6. Wire format: Brief (optional)

A Brief is a terse JSON format for output that another Executor will consume. It is a convention the Coordinator can ask for, not a mechanism the hooks enforce: handoffs that must hold are carried by the Manifest (§7), which is validated before the dispatch runs.

```json
{
  "v": 1,
  "brief_id": "01h2x3y4z5a6b7c8d9e0f1g2h3",
  "from": "arch-7b3",
  "to":   "be-9c1",
  "task_id": "auth-endpoints",
  "ctx": {
    "prior_runs": ["run-01h2x3a1"],
    "files": [
      ["src/auth/spec.md", "1-120"],
      ["src/auth/types.ts", "14-58"]
    ]
  },
  "out": {
    "files": ["src/auth/handlers.ts", "tests/auth.spec.ts"],
    "schema": "schemas/auth-response.json"
  },
  "tier":   "sonnet",
  "budget": 8000
}
```

Validation: the schema at `schemas/brief.schema.json` is shipped and `metaensemble/lib/manifest.py:validate_brief()` checks a Brief dict against it. Nothing calls it automatically. The Brief is in-prompt JSON between Agent/Task invocations and the runtime offers no hook point at which to intercept the prompt itself, so a Brief is validated only when the Coordinator, or a script, chooses to.

Persistence: Briefs live in the dispatch prompt context, not on disk. No hook writes the `runs.brief_in_path` / `runs.brief_out_path` columns, and the `<project>/.metaensemble/briefs/` directory is created empty. `/relaunch` shows a Brief when a Run recorded one and otherwise works from the Run history and the saved reports (§14).

Versioning: the `"v"` field is canonical. Future changes to the Brief schema bump the version; readers refuse unknown versions rather than guess.

Strictness: the Brief schema sets `additionalProperties: false` at the top level and inside its structured `ctx` and `out` objects, matching the Manifest's fail-closed posture in §7. Briefs deliberately stay narrow: cross-Executor wire traffic should carry the fields downstream Executors are known to consume, not ad hoc routing hints that disappear silently. Future Coordinator-only metadata belongs in a versioned `extras` field rather than as unknown top-level keys.

---

## 7. Handoff format: Manifest

```yaml
manifest_id: hm-019e4bb1-1099-7490-a187-e160e7827a5b
version: 1
from: arch-7b3
to: be-9c1
task: auth-endpoints

context:
  prior_runs: [run-01h2x3a1, run-01h2x3a2]
  files:
    - { path: src/auth/spec.md,  lines: 1-120, role: design-spec }
    - { path: src/auth/types.ts, lines: 14-58, role: types }

expected_deliverables:
  - path: src/auth/handlers.ts
    must_export: [login, logout, refresh]
  - path: tests/auth.spec.ts
    coverage: ">=80%"

constraints:
  model_tier: sonnet
  window_budget: 8000
  irreversible: false   # true: the Task cannot be undone from inside the project (§9)

acceptance:
  - "all expected exports present"
  - "tests/auth.spec.ts passes"
  - "no regression in tests/"

peer_review:
  mandatory_for_reversibility: true
  reviewer_role_must_differ: true
  min_reviewers: 1
  dissent_handling: surface_minority
```

YAML for human readability and git diff-friendliness; JSON Schema validation for correctness. Manifests live in `.metaensemble/manifests/<manifest_id>.yaml`. A dispatch names its Manifest with a `[manifest: <manifest_id>]` marker in its prompt, and the PreToolUse hook reads the file: a dispatch whose Manifest is missing or does not validate is refused, with the reason. The `peer_review` block governs cross-Role validation (see §12); the protocol makes review mandatory when the Task is irreversible and the flag `mandatory_for_reversibility` is true. `constraints.irreversible: true` is how a Manifest says its Task is irreversible: a push, a deploy, a publish, deleting or migrating data, a message sent to someone. The cost gate then holds the dispatch for the Principal whatever it costs (§9).

---

## 8. Lifecycle (hooks)

Hooks live in `metaensemble/hooks/`. Each is a Python script with no model calls. Every hook first finds the adopted project it is acting for (§4). With none, it answers "continue" and writes no project state.

| Event | Hook | Behavior |
|---|---|---|
| SessionStart | `session_start.py` | Load the Registry summary into Coordinator context and inject the 5-hour window status. Leave the pending Runs of *other* sessions pending, whether or not they were seen to stop, and say how many are unresolved: another session starting says nothing about whether theirs still run. Only a record past the horizon is closed here, as `unknown` (§8.1). Outside a project: plan telemetry only, plus one line when the folder was adopted by an earlier version or carries an adoption record made elsewhere. |
| PreToolUse (Task / Agent) | `pre_task.py` | Resolve the target Manifest. Validate it against the schema. Run the cost gate (see §9). A BLOCK rides the runtime's native permission surface — `hookSpecificOutput.permissionDecision: "deny"` with the full decision surface as `permissionDecisionReason`, plus the legacy `decision: "block"` / `reason` pair for older runtimes — so the Coordinator receives the four structured options inline as a proper denial instead of a generic hook error. On NOTIFY *or* BLOCK the same options are also persisted to `state/notifies/<session>-<ts>.json` or `state/blocks/<session>-<ts>.json` as the machine-readable record. On a dispatch that proceeds, write the pending record `state/pending/<run_id>.json`. |
| PreToolUse (Write / Edit / MultiEdit / NotebookEdit) | `file_event.py` | A write that carries the runtime's agent id was made by a dispatched Executor: if it resolves outside the project root it is refused with a recovery message. A write without one was made by the main session and is not restricted, with one exception: while a typed `/dispatch` command is being handled and no Run is in flight, direct file edits are refused so that the Coordinator spawns an Executor and produces a Ledger row. Only text the Principal typed counts as a command; tool output that happens to contain the same words does not. |
| PostToolUse (Task / Agent) | `post_task.py` | A **background launch** (`status: async_launched`) only tells the hook the runtime's id for the subagent: it is tied to the pending record and nothing is written. **Any other result** is the delivered outcome of a dispatch the session waited on, and the Run is written now (§8.1). The result finds its Run by `tool_use_id`, never by "the newest pending Run of the session". A result whose id matches no pending Run is never given to another one: if its Run is already recorded this is a second delivery, recognized by the id the Run keeps, and otherwise it is logged. Only a runtime that sends no id at all is matched by prompt and Role, and only to the single dispatch that fits; even then, a result that names an agent whose Run is already recorded is a second delivery and is ignored. |
| PostToolUseFailure (Task / Agent) | `post_task.py` | A dispatch that fails never reaches PostToolUse. Its Run is written as failed, with the runtime's error as the evidence. |
| PostToolUse (SubagentHandback) | `post_task.py` | A subagent can deliver its report through the hand-back tool instead of its last message. The report is stored on the pending record of the subagent that made the call. For a dispatch the session waits on, the Run is not yet tied to an agent at that point, so the report is held and used when the result arrives. |
| PostToolUse (Write / Edit / MultiEdit / NotebookEdit) | `file_event.py` | Record the file event under the agent id that made it, so the Run can persist `files_touched_json` and `tool_use_json`. A main-session write is never attributed to a Run. |
| PostToolUse (Write) | `deliverable_sync.py` | If a Deliverable was written under the project's report root (the `report_root` in `install-decisions.yaml`; `.metaensemble/reports/` for greenfield projects, an existing convention such as `.claude/reports/` otherwise), register its path in the deliverables index. |
| SubagentStart | `subagent_start.py` | Hand a standing Executor a short history of its own Runs, through the runtime's channel for adding context to a subagent (§14). A fresh Executor gets none. |
| SubagentStop | `subagent_stop.py` | A stop is a stop *attempt*: another hook can block it, and the subagent then carries on. So nothing is written to the Ledger here. The hook stores what it saw on the pending record of a background Run: when, the last message, the subagent's transcript, whether the runtime's list of work in flight showed the agent, and the gate's result (§10). A later stop overwrites it. Never blocks. |
| Stop | `session_summary.py` | For each background Run of this session: if the runtime still lists the agent as running, leave it pending, and note on the record that the list has shown it and, when a stop of it had already been seen, that it was listed after that stop. If the runtime no longer lists an agent it has listed before, the Run is over: its last stop is confirmed as the end when the runtime has not listed it since that stop and the agent's own transcript, read at that turn end, ends at that stop, and otherwise it ended without being seen to (§8.1). If the runtime sent no list, or its list has never shown the agent, nothing confirms a stop, and the Run waits for the session to end. Render the session digest: the Runs this session dispatched and their Executors and tokens, outputs, window % consumed. |
| SessionEnd | `session_end.py` | The session was seen to end, so every Run it still has pending is over. That is all it shows. Write each one: as `interrupted` when it was never seen to stop, and as `unknown`, with its report, when it was seen to stop and nothing confirmed that. A session that is only cleared or resumed is not taken as an end. |

Hooks register for both `Task` and `Agent` matchers. The agent runtime's subagent-dispatch tool has been called both names across versions; matching both ensures hooks fire regardless of which name the current runtime uses. The hook scripts accept either `tool_name` value.

Every hook is fast, idempotent, and errors are logged to the project's `.metaensemble/hooks/log.jsonl` for debugging (to `~/.metaensemble/hooks/log.jsonl` when no project is in play).

The order and the fields these hooks rely on were observed on Claude Code 2.1.334 and 2.1.337. For a dispatch the session waits on, the runtime sends PreToolUse, SubagentStart, SubagentStop, then PostToolUse with the completed result. For a background dispatch it sends PreToolUse, then PostToolUse with the launch and SubagentStart (in one order on 2.1.334 and in the other on 2.1.337), the parent's Stop with the agent still listed in `background_tasks`, SubagentStop (whose own copy of the list still shows the agent as running), and a later Stop with the agent no longer listed. When another hook blocks a stop, the agent's transcript goes on with what that hook told it, and a second SubagentStop follows (observed on 2.1.337, for both kinds of dispatch). When the session stops a background agent that is at work (the TaskStop tool), no SubagentStop follows, and the next Stop no longer lists the agent (observed on 2.1.337).

Support is decided by what an event carries, not by the runtime's version number. On a version that was not tested the hooks behave the same way: an event that carries the fields they read is recorded as on a tested version. Where a field is missing, the hooks do less and never guess. With no `status` on an Agent result, the result is treated as delivered and the Run is written at PostToolUse. With no agent id on a subagent's tool calls, files are not attributed. With no `background_tasks` on Stop, or with an entry on that list that carries no id, the list cannot show that an agent is gone: no stop is confirmed, and background Runs are written when the session ends, as `unknown` or `interrupted`. The same holds for an agent no list has shown. Where it was observed, the list names an agent by the agent's id. Nothing promises that, so an agent's absence counts only after the list has shown that agent, at a turn end while it ran or at its own stop. With no transcript of the agent's own that the hooks can read, a stop cannot be told from one that another hook blocked, so it is not confirmed: the Run is recorded when the list no longer shows the agent, as `unknown`, with its report. With no agent id on a background launch, the Run cannot be looked up in the list or tied to a stop, and it too is written when the session ends. With no id on the dispatch result, the result is matched only to the single dispatch that fits. Each Run records the runtime version that produced it.

### 8.1 Recording a Run — on evidence, once

The PreToolUse hook writes a pending record before the runtime spawns the Task. Later events add what they observe to it: the runtime's agent id, a stop attempt, a handed-back report, the gate's result. The Run is written to the Ledger exactly once, by `metaensemble/lib/lifecycle.py`, when one of these is observed, and the row's `end_evidence` says which:

| `end_evidence` | What was observed | `runtime_outcome` | `outcome` | What `ended_ts` is |
|---|---|---|---|---|
| `tool_result` | The dispatch's own result arrived. | `completed`, or `failed` when the result is an error | From the delivered report: `ok`, `partial` or `failed`. `unknown` if it delivered none. | The observed end. |
| `tool_failure` | The runtime reported the dispatch failed. | `failed` | `failed` | The observed end. |
| `subagent_stop` | A background agent was seen to stop, and at a later turn end of its own session the runtime, having listed it before, no longer lists it. It has not listed it since that stop, and the agent's own transcript was read and ends at that stop: it shows the agent finished, and nothing of its work after the stop. | `completed` | From the delivered report. | The observed end: the time of the stop. |
| `not_listed` | The runtime no longer lists a background agent, and no stop of it was confirmed: none was seen, the runtime listed the agent as running after the last one, the agent's own transcript shows it carried on after the last one, or that transcript could not be read or does not show the agent finished. | `ended_unobserved` | `unknown` | "Ended by": the Run ended then or earlier. |
| `turn_ended` | The turn ended and no result had been recorded for a dispatch the session waited on. | `ended_unobserved` | `unknown` | "Ended by". |
| `session_end` | The session was seen to end. | `ended_unobserved` | `interrupted` for a Run that was never seen to stop. `unknown` for one that was seen to stop and never confirmed. | "Ended by". |
| `horizon` | Nothing about the Run. Its record was still open when a session started after the horizon. | `unknown` | `unknown` | Only when the record was closed. |
| `operator` | Nothing about the Run. A person ran `metaensemble reconcile`. | `unknown` | `unknown` | Only when the record was closed. |

Only the first three rows are observations of the Run ending, and only two things show that a Run completed: its result was delivered, or its stop was confirmed. `end_exact` is 1 for those three rows and 0 for the rest.

For the rest, the last column says how far the time can be trusted. In the middle three the runtime showed that the Run was over, so it ended at that moment or earlier. In the last two nothing showed that. The time is when the record was closed: the Run may have ended long before, and nothing says it had ended at all. Read-only consumers get this as `ended_ts_is` (`ended_at`, `ended_by` or `closed_at`) beside each Run.

The Ledger itself refuses a row that says more than its evidence: `completed` without a delivered result or a confirmed stop; an `ok` or `partial` headline, or a check result, without `completed`; an exact end time, or a whole-Run token figure, for a Run whose end was not observed; and any of these claims on a row that names no evidence at all. The rule therefore does not rest on every caller getting it right.

An `unknown` or `interrupted` Run is refined to `budget_exceeded` when the parent transcript holds a budget-kill marker, and to `recording_failed` when the hook log shows that writing its result failed.

Four rules follow from writing on evidence:

- **Age is not evidence.** A pending Run is never closed because time has passed, short of the horizon (seven days by default; `lifecycle.unresolved_horizon_days` in `budgets.yaml`). A background agent can run for hours, and another session's Run may still be going. The horizon is a retention setting: how long a record is kept open while evidence may still arrive. Reaching it does not show that the Run ended, so the record is closed as `unknown`. Nothing runs on a timer either. The horizon is looked at when a session starts in the project, so a record past it stays open until then.
- **A stop is not the end until the Run's own session confirms it.** A stop is stored. What confirms it is a later turn end of the same session at which the runtime no longer lists the agent. The list counts only for an agent it has shown before, at a turn end while the agent ran or at the agent's own stop, so an agent it has never shown is not taken to be gone, and its Run waits for the session to end. A blocked stop is followed by a later one, which overwrites it, and the Run is written once, with the final report. When no later stop is seen (the agent was killed, or the event was lost), the agent's own transcript still shows that it carried on: it ends with something said to the agent after it had finished, or holds work stamped after the stop. Such a stop is not confirmed, and the Run is recorded as over without its end having been seen (`not_listed`). The first of the two signs does not depend on any clock. The second compares a time the runtime wrote with one the hook took: a record the runtime stamped later than it was made would read as work after the stop, and the Run would be recorded as `unknown`. Both are needed. On Claude Code 2.1.337 the runtime stamps what the hook told the agent before the framework's own hook has taken the time of the stop, so only the first sign shows an agent that was gone right after being told to go on. It sends the agent's next request once every hook of the stop has finished, so whatever the agent does next is stamped after that time. A stop is confirmed only on what that transcript shows. When there is no transcript of the agent's own to read (none is named or found, or it holds none of the agent's messages or no time for them), neither sign can be looked for, a blocked stop cannot be told from one that was the end, and the stop is not confirmed. Nor is a stop confirmed on a transcript that stops short of the agent's last message: it does not hold the end the stop reported, so it cannot show what followed it. The transcript is read at the turn end at which the list no longer shows the agent. A runtime that wrote an agent's transcript later than that would hide work done after a blocked stop; on Claude Code 2.1.337 the transcript held it by that turn end in every session observed. Nothing else confirms a stop: not another session starting, not a turn end for which the runtime sent no list, and not a session that merely sees the stop event. After `/clear` the conversation has a new session id, and an agent dispatched before it can stop under that id. The stop is stored on its Run, and the new session, which did not dispatch the Run, confirms nothing.
- **An unconfirmed stop gives a report and nothing else.** When a record is closed after a stop that nothing confirmed (the session ended, the horizon passed, or a person ran `metaensemble reconcile`), the Run keeps what the agent said, as its output and as `reported_outcome`. It is never recorded as completed, and its `outcome` is `unknown`, shown as `unknown (reported ok)`: it may have ended at that stop, or run on. None of the three ways of closing a record is evidence of which. If the runtime lists the agent as running after a stop, that stop can no longer be confirmed, however soon after it the listing came. A list drawn up a moment before the stop cannot be told from a stop that was blocked, and no margin of seconds is used to decide between them. A later stop is confirmed in the usual way.
- **The same record whatever the order.** Writing is keyed by `run_id` and `append_run` inserts under `ON CONFLICT(run_id) DO NOTHING`. An event handled twice, or after the Run is written, changes nothing, and a result delivered twice is never given to another dispatch. A stop or a handed-back report that is handled before its Run is tied to the agent is held and attached when it is.

Two more rules decide what a row says.

- **The report is what was handed back.** A subagent that uses the hand-back tool delivers its report through that call. What the runtime then returns as the result's content, and as the last message at its stop, is a short note or closing text. So a handed-back report is the Run's report whenever one is known: stored by the hook, held until the agent was known, or read from the agent's own transcript. The row's `deliverable_ref` says where the report came from (`handback`, `result`, `last_message`).
- **A token figure says whether it is the whole Run.** The usage a dispatch result carries covers its final request only. A Run's total comes from the agent's own transcript, counted once per message, and it is the whole Run when three things hold: the Run was seen to end; that transcript shows the agent's last message (a message that closes the turn, or a hand-back that the runtime marked as ending it); and the dispatch result, where it reports usage, reports the same figures as that message (`tokens_source: transcript`). Nothing is then taken from the result. A result that reports other figures contradicts the claim: its usage is the final request, so the transcript's last message is then not that request, or not all of it. The figure is then a floor (`transcript_partial`): what the transcript holds. When the transcript does not show the agent's last message, the figure is a floor too: what the transcript holds, with its last message raised to the result's figures where those are higher. Nothing in a result says which message it describes, and two requests can have the same counts, so counts never show that the transcript already holds the final request. They can only show that it does not. The floor is what is true either way. With no transcript of the agent's own, the final request is all there is (`result_last_request`, also a floor); with nothing at all the figure is an estimate. A Run closed without its end being seen has a floor too, whatever its transcript shows: a transcript that ends on a closing message is all the Run has used so far, and nothing shows it is all the Run will use. The session's own transcript is never summed in: it holds other agents' work too. Wherever a figure is shown it says what it is: the commands mark a floor with `≥` and an estimate with `~`, a total that holds either says how many, the summaries at session start and at the end of a turn carry a line when the window's dispatched Runs include either, and read-only consumers get `tokens_are` (`whole_run`, `floor` or `estimate`) beside each Run.

**Runs left unresolved, and `/clear`.** A cleared or resumed session fires SessionEnd without its background agents ending, so nothing is written for it. The conversation goes on under a new session id, and the Runs dispatched under the old one stay pending: no later turn end belongs to their session. They are not hidden. The session start says how many Runs from earlier sessions are unresolved and how old the oldest is, `/standup` and `/ledger` list them as dispatched and not yet recorded, and `metaensemble doctor` reports the ones that have been pending for long. Two things close such a record, both as `unknown`: the first session start after the horizon, and `metaensemble reconcile`.

A pending record the Ledger refuses — the insert raises, for example on a reference to a row that no longer exists — is moved to `<state>/pending/quarantine/<run_id>.json` rather than retried at every hook. The hook log records `pending-run-quarantined` with the destination path, and nothing scans the quarantine directory, so one bad record can neither fail every later hook nor generate a permanent error-log drip.

`metaensemble reconcile [--older-than-minutes N] [--dry-run]` is for the Runs that will never produce evidence: a runtime crash, a `kill -9`. It closes their records on a person's word, and a person's word is not evidence of how a Run ended, or that it has. So every record it closes is `unknown`, with `runtime_outcome` `unknown`, and the time written is when the record was closed. A Run that was seen to stop keeps the report of that stop and what it reported.

### Runtime rate-limit feed (statusline integration)

Beyond the lifecycle hooks, MetaEnsemble installs a statusline script
(`metaensemble/statusline/me_status.py`, configured in `settings.json` under
`statusLine`). Claude Code v2.1.80+ pipes a JSON payload to the
configured statusline command on every refresh; the payload includes
a `rate_limits` field with the 5-hour and 7-day window usage
(`used_percentage`, `resets_at`). The script captures that field to
`~/.metaensemble/state/runtime-rate-limits.json` atomically on every
refresh. The cost gate and the `/limits` / `/standup` tools read this
file as the authoritative window-state source — the runtime knows the
user's actual plan, and its `used_percentage` is more accurate than
any value MetaEnsemble could derive on its own. The capture file is
treated as fresh for five minutes; older snapshots cause the cost
gate to fall back to the configured `window_capacity_tokens`.

---

## 9. Cost gating — threshold-based escalation

Following the SRE error-budget pattern, AWS Budgets, and Kubernetes admission controllers: most decisions are auto-delegated to the Coordinator; only decisions above explicit thresholds escalate to the Principal. The Principal never sees boilerplate; only judgment calls that need them.

### Three states

| State | Trigger | Behavior | Token cost of the gate |
|---|---|---|---|
| **Auto** | AUTO on both axes AND reversible AND not novel | Coordinator decides, dispatches, logs to Ledger. Zero narration. | ~0 (numeric hook check) |
| **Notify** | At least one axis NOTIFY, none BLOCK | Surfaces a one-paragraph diagnosis and the same four structured options BLOCK would offer, with `default: proceed`. The dispatch is not held: it starts as the notice is shown, and changing course means stopping it. The structured payload is persisted to `state/notifies/<session>-<ts>.json` for Coordinator recovery. | ~40 tokens |
| **Block** | At least one axis BLOCK OR irreversible action OR novel pattern | Coordinator emits four structured options with token estimates and waits for the Principal. Default action is `paused`. Persisted to `state/blocks/<session>-<ts>.json`. | ~80 tokens |

The gate is two-axis. *Axis 1 — run size* compares the dispatch's estimated tokens to the **window capacity** (a fixed reference, not a moving denominator). *Axis 2 — window headroom* compares the **remaining percentage** of capacity to two thresholds, surfacing "running out of window" as its own independent signal regardless of how big the next dispatch is.

### Defaults (configurable via `~/.metaensemble/budgets.yaml`)

```yaml
thresholds:
  # Axis 1 — run size, as % of window capacity.
  run_soft_pct_of_capacity: 20      # substantive dispatch — NOTIFY
  run_hard_pct_of_capacity: 40      # outsized — BLOCK

  # Axis 2 — window headroom remaining, as % of capacity.
  window_warn_pct_remaining:  30    # warn when less than this remains
  window_block_pct_remaining: 10    # block all dispatches below this

  # Capacity fallback. Used only when the runtime's native rate_limits
  # feed is unavailable; otherwise the live percentage from
  # Claude Code's statusline payload is the source of truth.
  window_capacity_tokens: 88000

irreversible_actions:
  - "Dispatch matching git push|force-push|force push|rm -rf|drop table|drop database|truncate table"

novelty:
  treat_first_run_of_pattern_as_block: true
  drop_to_notify_after_n_runs: 2
  drop_to_auto_after_n_runs: 3

capacity_calibration:
  auto_calibrate_capacity: true     # consult runtime rate_limits feed
```

### Why this works

- **The threshold check runs in the PreToolUse hook as a numeric comparison.** Generating prose costs tokens; comparing numbers does not. The gate itself is near-zero cost.
- **Blocking emits a structured options table, never a paragraph.** The Principal sees a list, not a wall of text.
- **Irreversibility overrides cost.** A small dispatch that cannot be undone is still held, because what it can break matters more than what it costs. The gate judges a dispatch, so irreversibility is a property of the work a dispatch asks for. Its Manifest declares it (`constraints.irreversible: true`), or what it asks for matches the project's list: a `Dispatch matching <regex>` entry is matched, ignoring case, against the prompt, the description and the Manifest's task and acceptance criteria, and any other entry as a plain phrase. A match is a reason to ask the Principal, not proof. The gate does not see the commands an Executor goes on to run, or the Coordinator's own; the runtime's permission settings govern those. Entries written for earlier versions (`Write to existing files`, `Bash matching ...`, `any non-localhost network call`) described such single commands and writes. They are still read, and they never match a dispatch. A list made up only of such entries is read as if it also held the default `Dispatch matching` entry, so a project adopted earlier is not left without one; an empty list matches nothing. An entry that is not a valid expression holds every dispatch and is named in the reason: when the gate cannot tell, it asks.
- **Novelty wears off by running.** A Manifest pattern is a Role together with a Manifest's `task` name. The gate holds a pattern until it has finished successfully `drop_to_notify_after_n_runs` times (2), only flags it until `drop_to_auto_after_n_runs` (3), and lets it proceed quietly after that. Only a Run recorded as `ok` counts. A held dispatch runs when the Principal lets it, which is how a pattern becomes familiar. The gate needs no separate configuration to learn this; it reads the Ledger.
- **Irreversibility calls for peer review.** Beyond the hold for the Principal's approval, the protocol requires cross-Role peer review of irreversible work (see §12): the Coordinator gathers the reviewer's Deliverable before it brings the original work to the Principal. Cross-Role review surfaces errors and assumptions the executing Role would miss in itself. The gate enforces the hold. The review is a rule the Coordinator follows, and no hook checks that one took place.

### The Principal's decision

A held dispatch waits for the Principal, and each of the four options is a choice the Ledger records (`decisions`, §5). The gate gives a held dispatch the id its Run will carry and keeps a record of it under `state/blocks/`: that id, the grounds it is held on, the session, the Role, and fingerprints of the prompt, of the call's other parameters and of the Manifest file. `metaensemble decide <id> --gate cost --option <1-4>` writes the choice. When the same dispatch is sent again, unchanged and in the same session, and the last choice recorded for it is option 1, the hook moves the record to `state/blocks/used/` and lets the dispatch start under that id, so the Decision and the Run share it. Moving the record is something only one caller can do, so one choice starts one dispatch. A changed prompt, another model or other parameter, a changed Manifest, another Role or another session is a different dispatch and is judged afresh, and an unreadable record approves nothing. The reason of a held dispatch names every ground that holds it, and an approval covers those grounds: if the gate has a further one when the dispatch is sent again, it holds the dispatch and asks again. A dispatch held while an approval for the same work is on record is told so, with what keeps that approval from applying. The Principal is told, each time, which Decision let a dispatch through. The record shows that a choice was entered and when. It cannot show who entered it: the Coordinator enters it on the Principal's word, and `metaensemble ledger decisions` is where the Principal reads what was entered. Changing a threshold in `budgets.yaml` remains the way to relax the gate for good.

---

## 10. Deliverable check — output evaluation after a Run

The cost gate addresses the dimension of consequence — what is *about* to happen. The deliverable check addresses the dimension of output — what has *just* happened, for a Run that finished with a reported success. The files checked are the Manifest's expected deliverables when it declares any, otherwise the files the Run touched. Python files are checked by the built-in runners below; other files run the same five axes through project-configured commands (`axis_commands` in `quality.yaml` — e.g. `npm test` as the correctness command), each reported under a distinct `<axis>:cmd` name. An axis with nothing to check or no tool to check it with is reported as not run, never as a pass. A Run that produced no files has nothing to check, and its record says so. Both gates share the same three-state grammar (AUTO / NOTIFY / BLOCK), the worst-of-axes aggregation, and the structured-options Principal surface. The gates run at different moments because the data they need lands at different moments: cost is a property of the intended Run and is knowable before the dispatch; deliverable quality signals are only knowable once the Run has finished.

### Five axes

| Axis | Tool | AUTO | NOTIFY | BLOCK |
|---|---|---|---|---|
| Correctness | pytest, judged by its exit status | exit 0, at least one test | 1–2 failures | 3+ failures, or the run did not complete (collection error, internal error) |
| Security | bandit (+ optional pip-audit) | zero medium+ | 1+ medium | 1+ high or critical |
| Maintainability | ruff issue count (SonarQube A/B/C/D/E mapping) | A or B (0–5) | C (6–15) | D or E (16+) |
| Complexity | radon McCabe per function | < 10 | 10–15 | > 15 |
| Coverage | coverage.py absolute line floor | ≥ 85% | 80% to under 85% | under 80% |

Final state is the worst of the axes that actually ran (`worst_state` in `metaensemble/lib/quality_gate.py`). The mapping anchors to industry sources: Snyk's medium-severity PR-check default, SonarQube's SQALE issue-count grades, McCabe's stable 10-and-15 thresholds since 1976, NISTIR 8397's 80% coverage floor.

Two details keep the verdict tied to what happened. The correctness axis reads pytest's exit status, not the wording of its summary: 0 with at least one test is a pass, 1 is a failure however few, 2 to 4 mean the run did not complete, and 5 (no tests collected) means the axis did not run. The coverage axis measures: the test suite runs under coverage.py in the same pass, so the figure belongs to this run; without that, the project's own `.coverage` file is used and the finding says so; with neither, the axis did not run.

### What each axis reports

Each axis carries one of four statuses, stored with the findings:

| Status | Meaning |
|---|---|
| `passed` | The axis ran and found nothing above its threshold. |
| `failed` | The axis ran and found something. Its state is NOTIFY or BLOCK. |
| `not_run` | The tool is not installed, there was no file for it to check, it timed out, or it produced no usable result. The reason is recorded. |
| `disabled` | Turned off in `quality.yaml`. |

The Run's `verified_state` follows from the statuses: `verified` only when every enabled axis ran and passed; `failed` when an axis ran and did not pass; `partial` when nothing failed and some axes did not run; `not_run` when none ran. The summary names the axes that did not run. A gate with nothing to say never reads as "clear".

### Hook contract

The gate runs once per finished Run, at the moment the Run's output is known: in the SubagentStop hook for a background agent (in the agent's own time, so the result is ready when the Run is written), and when the result arrives for a dispatch the session waited on. It does not run at SessionEnd, where the runtime allows very little time; a Run written there without a stored result is recorded as not checked, with that reason.

1. Take the Manifest's `expected_deliverables`, or the files the Run touched when it declares none. Resolve them against the project root, and run every tool there.
2. Load `<project>/.metaensemble/quality.yaml` over `~/.metaensemble/quality.yaml` over `_DEFAULT_QUALITY` in `metaensemble/lib/config.py`.
3. For each axis, invoke its runner (`metaensemble/lib/quality_runners.py`). Each runner returns a `QualityAxis` with a state, a status, findings, and a raw metric. Tools are looked up in the project's own virtual environment first.
4. Aggregate with `worst_state`; build a `QualityGateDecision` carrying the axes, the `verified_state`, the four-option Principal surface (when state ≠ AUTO), and the one-paragraph English summary.
5. Persist `quality_state`, `quality_findings_json` and `verified_state` on the Run row in the Ledger.
6. On NOTIFY or BLOCK, show the Principal the surface below (`systemMessage`). After a dispatch the session waited on, that is when the result arrives, and the Coordinator is given the same text (`additionalContext`). A background Run is written at the end of a turn, and its surface closes that turn's summary; the Coordinator is not given it.

### Tool installation

Runners are declared in `pyproject.toml` under `[project.optional-dependencies] quality = [...]`. Install with `pip install "metaensemble[quality]"`. The five tools (bandit, ruff, radon, coverage, pip-audit) are independent; a missing tool leaves its axis `not_run` and the Run `partial` at best, rather than failing closed or passing silently.

### Principal-facing surface

The gate's summary, four options, and the command that records a choice against the Run's id:

```
## MetaEnsemble quality gate — Run {run_id}
Quality gate would BLOCK this Deliverable. Failures: {axis} → {state}: {first finding} (+{n} more); ...

Options:
  1. Accept the Deliverable as-is — log the override in the Ledger
  2. Send to peer review — a second Executor of a different Role checks the findings
  3. Re-dispatch with the findings folded into the Manifest's acceptance criteria
  4. Split — dispatch the remediation as a separate Task

The Principal's choice is recorded with: "$HOME/.metaensemble/runtime/bin/me-run" decide {run_id} --gate quality --option <1-4>
```

On NOTIFY the summary reads `Quality gate would NOTIFY. Concerns: ...`. When some axes did not run, it ends by naming them. The surface carries no default line: the Run is over, and the Deliverable stays as it is whatever is chosen. The Coordinator surfaces the options without inventing new ones, the same discipline the cost gate enforces.

### Why after the Run

The cost gate fires before dispatch because cost is a property of the *intended* Run. Quality is a property of what was actually produced, so it must fire after the Deliverable lands. The asymmetry shows in the failure mode: a cost-gate block prevents a Run that would have happened; a quality-gate block does not undo the Run — it surfaces options for what to do with the Deliverable that already exists.

### The Principal's decision on a Deliverable

The Principal accepts the Deliverable as it is (option 1), routes it to peer review, re-dispatches, or splits the work, and `metaensemble decide <run_id> --gate quality --option <1-4>` writes the choice to the Ledger (`decisions`, §5). Option 1 is recorded as overriding the gate, with the axes that had flagged the Deliverable and what each had found. The Run row is not changed. After a foreground dispatch the surface goes to the Principal and to the Coordinator. A Run recorded when a turn ends ran in the background: its surface closes that turn's summary, for the Principal, and the Coordinator is not given it. A Deliverable the gate did not flag asks for no decision, and none can be recorded for it. Project-level threshold relaxation lives in `<project>/.metaensemble/quality.yaml`.

---

## 11. Integration with the agent runtime

MetaEnsemble does not invent runtime primitives. It composes existing ones:

| MetaEnsemble primitive | Agent runtime mechanism |
|---|---|
| Role | Markdown file in `roles/` (extended frontmatter on the standard agent spec format) |
| Executor dispatch | Task invocation with the Role's spec loaded |
| Multi-instance | Multiple parallel Task invocations in one Coordinator response |
| Brief (optional) | Structured JSON passed in a Task prompt or answer, generated by the wire output style |
| Deliverable | Markdown report written by the Executor, captured by the deliverable output style |
| Lifecycle hooks | Native session, tool, subagent and stop hooks |
| Continuity | The SubagentStart hook's `additionalContext`, the runtime's channel for adding context to a subagent |
| Knowing whether a background agent is still running | The `background_tasks` list the runtime sends with Stop |
| Slash commands | Native custom commands |
| State persistence | SQLite on disk; no runtime feature required |

The two shipped output styles are both first-class runtime assets. `deliverable` is the default and is for Principal-facing Markdown. `wire` is for a terse JSON answer that another Executor will consume, when the Coordinator asks for one. Installer layout only changes their installed names: `metaensemble-wire.md`/`metaensemble-deliverable.md` in namespaced layout, `wire.md`/`deliverable.md` in top-level layout.

This is why MetaEnsemble can ship today. Every required primitive exists; MetaEnsemble is the conventions layer that gives them a coherent shape.

---

## 12. Multi-instance patterns

Default dispatch is N=1 — one Executor per Role per Task. The Principal opts in to parallelism explicitly:

### Solo (default)

```
/dispatch implement-auth-endpoints --role backend
```

One Executor. One Run. One Deliverable.

### Fan-out

```
/dispatch explore-cache-strategies --role backend --fanout 3
```

Three Executors from `backend`, each given a divergent prompt (different hypothesis or constraint). Three Deliverables. Coordinator synthesizes; the Principal sees the synthesis plus links to each independent Deliverable.

### Consensus

```
/dispatch review-pr-42 --role review --consensus 3
```

Three review Executors execute the same task. Outputs are joined into a majority/dissent report. The majority is the position held by the most reviewers, not the first one read; every other position is listed with the reviewers who hold it, and a tie is reported as a split with no majority. Diverging signals surface explicitly rather than averaging away.

### Shadow

```
/dispatch tier-test --role test-engineer --shadow sonnet,haiku
```

Two Executors from the same Role on the same task at different model tiers. Used to validate downward tiering before committing to a model change in the Role spec.

### Team dispatch (Coordinator-as-head)

```
/dispatch ship-the-password-reset
```

The Coordinator reads a Manifest whose `delegates_to` block lists the
team members (sub-Roles) and their budget shares, then dispatches each
member as its own Run in parallel. The members are siblings under one
shared `task_id`, not nested under a head Executor: Claude's runtime
does not permit a subagent to invoke `Agent` itself, so the Coordinator
plays both chief-of-staff and team-head roles. The Coordinator collects
each member's Deliverable and synthesizes them into one report.

The pattern is faithful to the M-form concept Alfred Sloan introduced
at GM in 1923 and Williamson formalized: separating coordination from
execution, with each team owning a coherent outcome. The structural
difference from a literal M-form is that the head is the same agent
that runs the session (one less indirection); the trade-off is that
the Coordinator's context is shared across all team plans, which
constrains the maximum team count and total parallelism per session.
For a typical Task, three to five team members under one Coordinator
is comfortable.

### Peer review

```
/dispatch deploy-prod-changes --role devops --peer-review security,sre
```

An Executor of one Role completes the work, and one or more Executors of *different* Roles validate it. Cross-Role review surfaces errors and assumptions the executing Role would miss in itself, which is why productive teams routinely send backend changes to security review and architectural decisions to SRE review. Same-Role peer review is structurally weak; the value comes from the validating Role having a perspective the executing Role lacks.

For irreversible actions (matching the cost gate's reversibility check in §9), peer review is **mandatory** rather than optional. The Coordinator triggers it when a Manifest declares its Task irreversible (`constraints.irreversible: true`) and its `peer_review.mandatory_for_reversibility` flag is set. The hold is enforced: the gate does not let the dispatch start until the Principal chooses. The review is a rule of the Coordinator's protocol, and no hook checks that one took place. Manual invocation via `--peer-review <reviewer-role>,...` works for any Task at any time.

The Coordinator's synthesis surfaces any dissenting reviewer position alongside the executing Executor's Deliverable. A 2-1 split between a primary review and two dissents produces a Deliverable that names both positions with their reasoning. Dissent is not averaged away. The Manifest fields that govern this pattern are `peer_review.mandatory_for_reversibility`, `peer_review.reviewer_role_must_differ`, `peer_review.min_reviewers`, and `peer_review.dissent_handling`, defined in §7.

Every variant logs distinct Executors with shared `parent_task_id` and divergent `parent_executor_id` lineage in the registry.

---

## 13. Role lifecycle

A Role is not a static spec. It is a versioned organizational structure with a creation event, an onboarding phase, ongoing versioning, and an eventual sunset. Treating Role specs as durable lifecycle artifacts rather than disposable prompts is what allows institutional memory to accumulate at the Role level rather than the conversation level.

### 13.1 Creation

Roles enter the system in two ways. The first is **manual creation** by the Principal: a new file at `roles/<role_id>.md` with the spec frontmatter populated (responsibilities, model tier, allowed tools, output style, onboarding fields), committed to the project's `.metaensemble/`. The Coordinator picks up the new Role on the next session. The second is **observability-driven recruitment**, reserved for a later release, in which the Ledger surfaces patterns of bad-fit work and proposes a new Role spec for Principal approval. Only manual creation ships today.

### 13.2 Onboarding

A newly created Role enters the system without local knowledge. Its first Executor would, by default, operate without the institutional context that productive specialists rely on, and even the explicit, articulable layer of that context is non-trivial. The Role spec's `onboarding` block addresses this by declaring what the new Executor should read before its first dispatch:

```yaml
# Excerpt from roles/security.md frontmatter
onboarding:
  read_first:
    - reports/arch/system-overview-20260301.md
    - reports/security/threat-model-baseline-20260315.md
  coordinate_with: [backend, devops, sre]
  conventions:
    - metaensemble/conventions/security-review-checklist.md
  mentor_role: code-quality
```

The `onboarding` block ships as a field of the Role spec. Loading it is not automated yet (§13.5): nothing reads the block at dispatch, so today the Coordinator hands a new Executor this context by listing the same files in the dispatch Manifest. The intended behavior is that onboarding is loaded on the first dispatch of any Executor of the Role and not again, because from the second dispatch on the Executor is handed its own Run history (§14). **Onboarding is meant to fire once per Executor identity, not once per Run**, with the Ledger query `runs WHERE executor_id = ?` as the "is this a first dispatch?" check.

Onboarding has the same shape as the typed handoff in §7: file pointers, peer references, convention references. It is a Manifest, written ahead of time, that defines the new Role's institutional context.

### 13.3 Versioning

Role specs are versioned. The frontmatter `version` field follows semver. Breaking changes (renamed responsibilities, removed tools, changed model tier) bump the major version; additive changes (a new convention reference, a new mentor pointer) bump the minor; clarifications and typo fixes bump the patch. When a Role's major version bumps, all existing Executors of that Role are flagged for Principal review. The Principal decides whether to retire them and spawn new Executors against the new spec, or migrate them via a one-time onboarding pass to the new spec's added context.

### 13.4 Sunset

Planned lifecycle semantics: Roles unused for 60 days should be flagged for archive. Archive will not delete the Role — it will move the spec to `roles/_archive/<role_id>.md` and mark all Executors of that Role as `status: retired`. The archive is intended as a soft delete: restoring a Role should be a single-file move back, with all prior Run history intact in the Ledger. The 60-day auto-flag and manual archive command are reserved for a later release; the Role fields that make this lifecycle possible ship today, but nothing enforces or executes archiving.

### 13.5 What ships today

| Capability | Shipped | Reserved |
|---|---|---|
| Manual Role creation | ✅ | |
| Onboarding block (field in spec) | ✅ | |
| Role version frontmatter (field in spec), recorded on every Run | ✅ | |
| A standing Executor handed its own Run history at dispatch | ✅ | |
| Onboarding loaded on first dispatch | | not yet |
| Auto-retire Executors on major version bump | | not yet |
| Manual sunset / archive | | not yet |
| Observability-driven recruitment | | not yet |
| Sophisticated onboarding synthesis | | not yet |
| Sunset auto-flag at 60 days | | not yet |

---

## 14. Continuity and cross-session relaunch

Executor identity is a registry row, so it persists trivially. What gives the identity substance is the record behind it: every Run's outcome, how far it was verified, the files it touched, and the report it delivered. When an Executor names no file of its own, its delivered report is saved at `<report_root>/runs/<run_id>.md`, and the Run points at it. Continuity reads that record.

**At dispatch.** When a dispatch reuses a standing Executor, the SubagentStart hook hands the subagent a short history before its first prompt, through the runtime's own channel for adding context to a subagent. The history lists its recent Runs, newest first: when, the outcome and how far it was verified, where the report is, and the files touched. It carries pointers, not contents, and is capped at five Runs and about 1,800 characters, so continuity costs a few hundred tokens however long the history grows. A fresh Executor has no history and gets none. If the session has dispatches waiting for more than one Executor of the same Role, nothing is added: a history handed to the wrong colleague is worse than none.

**Cheap relaunch (default):**

```
/relaunch arch-7b3
```

Loads:
- The Executor's identity and status
- Its recent Run history (the last eight Runs), with outcomes, verification and report paths
- The summary section of its most recent report
- The list of related Executors (for handoff context)
- The most recent Brief, when a Run recorded one

This is enough to continue most lines of work without re-reading full prior outputs.

**Deep relaunch:**

```
/relaunch arch-7b3 --full
```

Loads everything cheap relaunch loads, plus:
- A longer history (up to fifty Runs)
- The full text of its most recent reports (up to five)

Use deep relaunch when the cheap version proves insufficient — never as the default. Cost is proportional to the Executor's Run history length.

The Coordinator composes the new dispatch with a `[continuing: <alias>]` marker, so the recording layer reuses the Executor's row and the new Run joins the same history.

---

## 15. Performance properties

MetaEnsemble's design produces measurable budget benefits. The summary below is the architectural framing. The binding engineering contract — token budgets, time budgets, named rules, and CI-gated benchmarks that block any regression — lives in **[PERFORMANCE.md](./PERFORMANCE.md)** and is required reading before performance-sensitive implementation work.

| Property | Mechanism | Where it is measured |
|---|---|---|
| Per-Executor model tiering | Role spec declares tier; only Roles that need Opus get Opus | Ledger; PERFORMANCE §1.1 |
| Eliminated re-search | Manifests carry typed file/line pointers | Hook log; PERFORMANCE §1.1 |
| Compact handoff | A Manifest points at files and line ranges instead of restating them; an optional Brief is terse JSON | `test_perf_handoff.py`; PERFORMANCE §4 |
| Window-aware dispatch | PreToolUse hook blocks at hard cap | Ledger; ARCHITECTURE §9 |
| Less re-derivation | A standing Executor is handed pointers to its own prior reports instead of starting cold | `test_perf_e2e.py`; PERFORMANCE §2 |

Every claim about MetaEnsemble's performance is tied to a measurement in the Ledger or to a benchmark in PERFORMANCE.md §4. No claim ships without backing data from MetaEnsemble's own runs, and no implementation lands that violates the engineering rules in PERFORMANCE.md §3 without explicit revision of those rules in the same change.

---

## 16. What changes in v0.1.0 versus later

**v0.1.0 ships:**
- All schemas and the typed substrate, including peer-review and onboarding fields
- All hooks
- Solo, fan-out, consensus, shadow, and peer-review dispatch patterns
- Cheap relaunch
- Cost gating with auto / notify / block states
- The full slash command surface
- Core / User / Project layering with `metaensemble init` bootstrap
- Manual Role lifecycle: creation, semver version field, onboarding schema field

**Reserved for after v0.1.0:**
- Deep relaunch optimizations (caching of prior context)
- Cross-repo Executors (single-repo only at v0.1.0)
- Observability-driven recruitment subsystem (v0.2.0)
- Manual sunset/archive and the 60-day auto-flag
- Sophisticated peer-review dissent synthesis (basic minority-surfacing ships in v0.1.0)

This sequencing keeps the launch surface small and verifiable. Every reserved feature has a clear acceptance criterion before it ships.

---

## 17. Deployment architecture

A system that exists in code but not in deployment is not a system. The architecture described in the prior fifteen sections — the layers, the primitives, the contracts, the lifecycle — becomes useful only once it enters a project that already has its own conventions and a user who has invested in their existing workflow. The deployment architecture is the load-bearing piece that makes everything above operationally real.

Two operational phases govern deployment. The **inspection phase** reads the user's `~/.claude/` and the project's `.claude/` to take typed inventory of existing artifacts, detect name collisions with MetaEnsemble's curated set, and propose per-Role relevance from filesystem signals. Inspect writes a short Markdown report at `<project>/.metaensemble/inspection-<timestamp>.md` AND a companion `install-decisions.yaml` — the user's editable choice surface. Every agent and every curated Role gets one entry with a sensible default and a one-line rationale; the user edits the lines they disagree with and saves. No other state changes during inspection.

The **install phase** reads `install-decisions.yaml` and honors every per-agent choice, and ends by writing the adoption record (§4) that makes the folder a project. The layout flag controls only where MetaEnsemble's own pieces install — namespaced subdirectories in `namespaced` layout, top-level placement with collision refusal in `top-level` layout. The four agent-handling cases (`collision`, `user_unique`, `curated_relevant`, `curated_optional`) and the seven actions (`keep_yours`, `take_ours`, `keep_both`, `preserve`, `convert`, `activate`, `retire`) are defined in DEPLOYMENT.md and consumed by the installer at plan time. Every applied action is recorded in a backup directory at `<project>/.metaensemble/backups/<timestamp>/`. The full set is reversible by `metaensemble unadopt` (project scope) and `metaensemble user-teardown` (user scope), which walk every install's plan in reverse chronological order. `metaensemble export-agents` provides a parallel escape hatch that reverse-converts Roles back to Claude Code agent files even when the install backups directory is missing.

The Coordinator reads `<project>/.metaensemble/active-roles.yaml` at dispatch time. The file lists every Role the Coordinator can dispatch in this project: the user's preserved native agents, the user's converted Roles, the curated Roles the user activated, and (for `keep_both` collisions) the `-me`-suffixed curated counterparts. Names the user explicitly retired live in `inactive_roles`; the Coordinator refuses dispatches against them.

The full deployment behavior, the per-action handling, the recovery paths, and the reversibility contract are documented in [`DEPLOYMENT.md`](./DEPLOYMENT.md). The short version: the installer respects what the user already has, asks for explicit per-agent choice, refuses to do semantic rewriting of user content, and treats reversibility as a tested contract rather than a documented intention.
