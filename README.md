# MetaEnsemble

**Stable identity, typed contracts, and observable runs for ensembles of cognitive agents.**

MetaEnsemble gives every agent a persistent ID, every handoff a schema-validated contract, and every run an entry in an append-only ledger. Multiple agents instantiated from one Role specification execute in parallel. Identities survive across sessions.

**v0.4.0 status:** feedback-first release. This version changes where the framework writes, what it records, and what its cost gate holds and lets through. It acts only in a project that has adopted it. It writes a Run once, on evidence of how the Run ended, and keeps apart what the agent reported, what the runtime established, and what a check verified. A dispatch the cost gate holds proceeds when you choose to let it, and the Ledger records what you chose at a gate. How work is dispatched does not otherwise change. It was tested on Claude Code 2.1.337. A project adopted with an earlier version is moved over with `metaensemble migrate`; see [CHANGELOG.md](./CHANGELOG.md).

**Measured calibration (on v0.3.0, not re-run for this version):** the first full-tier cycle (320 live runs, 8 cells × 8 software tasks × 5 seeds) found acceptance-quality parity with strong single-agent baselines at a 1.55× token premium on tasks that fit one context, that every protocol primitive is load-bearing (ablations degrade it — the Manifest most), and that the full protocol more than doubles the runtime's default-subagent baseline. No quality-per-token superiority is claimed for this task class. See [SYSTEM-CARD.md](./docs/SYSTEM-CARD.md) and `evals/reports/20260704T140844Z-full.md`.

---

## Why MetaEnsemble exists

Coordinating multiple cognitive agents tends to fail in the same three places:

1. **No stable identity.** Each agent invocation is anonymous. No way to say "follow up with the same Executor next week."
2. **No typed handoffs.** Context passes between agents as free-form prose. Every receiver re-derives state by searching, re-reading, re-grepping.
3. **No observability.** Token spend, model choice, outcome — nothing captured per run. Optimization is guesswork.

MetaEnsemble addresses all three at the substrate, not as features. Every primitive in the system carries an ID, every handoff contract is schema-validated before the dispatch runs, and every dispatched Run lands in the Ledger.

---

## What MetaEnsemble gives you

- **Persistent identities.** Every Executor has a UUIDv7 and a short alias (`arch-7b3`). Resume any past Executor across sessions with `/relaunch arch-7b3`.
- **Typed contracts.** Handoffs travel as YAML Manifests, validated against a JSON Schema before the dispatch runs. A Manifest carries typed pointers to files, line ranges and prior Runs, so the receiving Executor is told where to look.
- **Observable runs.** An append-only Ledger (SQLite) records every dispatched Run: the Executor, the Role version, the model, the tools used, the token cost, the files touched, the output, the gate state, the review findings, and the outcome. A Run is written once, on evidence of how it ended. What the agent reported, what the runtime established, and what a check verified are separate fields, so a reported success is never shown as a verified one.
- **MetaEnsemble dispatch.** Spawn N Executors from one Role spec for parallel hypothesis exploration, consensus review, or fan-out implementation. Default is N=1; multi-instance is opt-in and currently validated at the planning/protocol layer.
- **Cross-session continuity.** An Executor's identity is a Ledger row, not a live process. Every Run's delivered report is saved in the project. When a standing Executor is dispatched again it is handed a short history of its own Runs: how each ended, how far it was verified, and where its report is. `/relaunch` shows the same history, and `--full` includes the reports.
- **A check that says what it checked.** A finished Run is checked across correctness, security, maintainability, complexity and coverage. Each axis reports passed, failed, not run or disabled. A Run counts as verified only when every enabled axis ran and passed.
- **Threshold-based cost gating.** The Coordinator auto-decides cheap, reversible work. It surfaces only the calls that warrant Principal judgment, with a short diagnosis and a set of structured options — never as conversational back-and-forth. Work that is costly, declared irreversible, or new is held until you choose, and letting it proceed is one of the four options. Each choice you make at a gate is written to the Ledger: what the gate said, what you chose, and whether that let through something the gate had held or flagged (`metaensemble ledger decisions`).
- **A boundary you can see.** The hooks act only in a project that you adopted on this machine, marked by an adoption record that `metaensemble adopt` writes. Nothing is written anywhere else, and a folder that arrives with a record of its own, or a copy of a project you adopted, is not acted on until you adopt it.

---

## Primitives

| Term | Shape | What it is |
|---|---|---|
| **Principal** | The human running the system | The person who dispatches work and approves above-threshold decisions. Maps to the IAM Principal concept. |
| **Coordinator** | The main agent in the active session | Plans Tasks, dispatches Executors, validates contracts, synthesizes Deliverables. Maps to the Kafka / ZooKeeper / Cassandra coordinator pattern. |
| **Role** | Markdown file with frontmatter spec | The Job Description. Declarative, versioned. Maps to a Kubernetes Deployment spec or IAM Role. |
| **Executor** | Row in the registry, identified by UUIDv7 + alias | A live instance of a Role. Multiple per Role per Task. Survives sessions. Maps to a Spark Executor or K8s Pod. |
| **Task** | Unit of work | What the Principal asks the ensemble to do. Has dependencies, expected deliverables, budget. |
| **Run** | Row in the Ledger | One execution attempt by one Executor for one Task. Maps to an MLflow run. |
| **Brief** | Optional JSON message | A terse format, described by a schema, that the Coordinator can ask an Executor to answer in when its output feeds another Executor. Nothing requires one, and the hooks do not record them. |
| **Manifest** | Schema-validated YAML | Handoff contract. Typed pointers to files, line ranges, schemas, prior runs. Maps to a dbt or OpenAPI manifest. |
| **Deliverable** | Markdown report | Human-readable output. English prose. Institutional memory. |
| **Ledger** | SQLite database | Append-only log of every dispatched Run. Queryable. Maps to MLflow tracking. |
| **Registry** | View over the Ledger + Executor table | Current-state snapshot. Live Executors, open Tasks, dependencies. Maps to a service-mesh control-plane view. |
| **Dispatch** | Verb / slash command | The act of launching N Executors of a Role for a Task. |

---

## High-level flow

```
                ┌─────────────────────┐
                │      Principal      │  (you)
                └──────────┬──────────┘
                           │ intent
                ┌──────────▼──────────┐
                │     Coordinator     │  plans, dispatches, synthesizes
                └─────┬────────┬──────┘
                      │        │
        ┌─────────────┘        └───────────┐
        │                                  │
   ┌────▼─────────┐                ┌───────▼──────┐
   │ Role: backend│                │ Role: review │
   │  spec file   │                │  spec file   │
   └────┬─────────┘                └───────┬──────┘
        │  dispatch N=2                    │  dispatch N=3
   ┌────┴────┐                       ┌─────┼─────┐
   ▼         ▼                       ▼     ▼     ▼
 ┌─────┐  ┌─────┐                  ┌────┐┌────┐┌────┐
 │be-1 │  │be-2 │                  │rv-1││rv-2││rv-3│
 └──┬──┘  └──┬──┘                  └─┬──┘└─┬──┘└─┬──┘
    │ Run    │ Run                   │     │     │
    ▼        ▼                       ▼     ▼     ▼
 ┌────────────────────────────────────────────────┐
 │                Ledger (SQLite)                 │
 └────────────────────────────────────────────────┘
                          │
                          ▼
                  ┌──────────────┐
                  │ Deliverables │  English, for humans
                  └──────────────┘
```

A single `/dispatch` produces N Executors across one or more Roles. Each Executor's Run is recorded in the Ledger, and what it delivered is saved in the project. The Principal reads Deliverables and the standup view.

---

## What a Run leaves behind

- **A row in the Ledger.** Who ran, under which Role version, on which model, with which tools and at what token cost, which files it touched, how it ended, and what the check found.
- **Its report, in the project.** The Deliverable the Executor wrote, or the report it handed back, saved under the project's report root. The Run points at it. This is what a later dispatch of the same Executor is pointed to, and what `/relaunch` reads.

A Run can also answer in a **Brief**: a terse JSON format for output that another Executor will consume. It is a convention the Coordinator may ask for (`[output_style: wire]`). Nothing requires it and the hooks do not record it.

---

## How it runs

MetaEnsemble runs entirely on your laptop. Install the package, register it with your local agent runtime, adopt a project, and dispatch. No servers, no cloud accounts, no hosting. Your Ledger, your Executors and your reports all live on your filesystem, inside the project that adopted the framework.

The Ledger is one SQLite database. To copy or protect it, use `metaensemble backup`, which takes a snapshot through SQLite's own backup interface, checks it against the Ledger, and proves it restores. A plain copy of `department.db` can miss Runs that are still in SQLite's write-ahead log. `metaensemble restore` puts a snapshot back, and `metaensemble ledger export` writes the Runs as JSON lines for reading elsewhere.

---

## Adopting MetaEnsemble in your project

MetaEnsemble is project-agnostic by design. Three layers, with project-specific knowledge confined to the project layer:

```
metaensemble/                           # shipped with MetaEnsemble; project-agnostic
~/.metaensemble/                # per-engineer preferences; the vendored runtime (runtime/, runtime-versions/); the runner at runtime/bin/me-run
<your-project>/.metaensemble/   # project-specific state, manifests, and install decisions
```

The adoption flow has two layers, asked separately:

```bash
metaensemble setup               # interactive wizard: picks a project, asks for layout, runs the two steps below
```

The wizard lists every Claude Code project on this machine, lets you pick one, asks once for the layout (namespaced or top-level), and then runs `user-setup` and `adopt` in sequence. The two underlying commands are explicit if you prefer them:

```bash
metaensemble user-setup --layout=namespaced    # once per machine: vendors runtime to ~/.metaensemble/runtime/, wires commands/hooks/statusline
# or
metaensemble user-setup --layout=top-level # same, but slash commands install top-level under ~/.claude/commands/

metaensemble adopt                         # per project: writes <project>/.metaensemble/ and honors install-decisions
```

`user-setup` is global (one layout for the whole machine; re-run with a different layout to switch). `adopt` is per-project and portable — run it once per project you want to register.

`adopt` writes an adoption record at `<project>/.metaensemble/adoption.json`. That record is what makes a folder a project: the hooks find it by walking up from the session's working directory, so a session in a subfolder records into the project, and a session anywhere else records nothing and creates nothing. The record counts for the folder it was made in: a copy of the project, or the project after you move or rename it, is inert until you run `metaensemble adopt` there. A project adopted with a version before 0.4.0 has no record yet; run `metaensemble migrate` in it (`--dry-run` first shows what it would do). The migration snapshots the Ledger before it changes anything and can be undone with `metaensemble migrate --rollback`.

The inspection is the load-bearing piece. It writes two files into `<project>/.metaensemble/`:

- A short Markdown report naming what was found, what we recommend, and why.
- `install-decisions.yaml`, the editable choice surface. Every agent in your setup and every curated Role MetaEnsemble ships gets one entry with a sensible default. It also records the project's memory surfaces (`CLAUDE.md` and friends) so dispatch contracts hand Executors your existing project memory instead of rebuilding it. Read once, edit only what you disagree with.

Per-agent decisions span four cases (`collision`, `user_unique`, `curated_relevant`, `curated_optional`) and seven actions (`keep_yours`, `take_ours`, `keep_both`, `preserve`, `convert`, `activate`, `retire`). The installer reads the file and honors every choice. Nothing the user authored is silently converted; the default for every collision is to keep the user's agent.

Recovery mirrors the install split. `metaensemble unadopt` reverses one project's adoption: it walks `<project>/.metaensemble/backups/` in reverse, reverses project-scope actions, strips the managed `.gitignore` block, and leaves user-level integration intact. `metaensemble user-teardown` reverses `user-setup` by removing managed `~/.claude/` symlinks and hook entries. Each command accepts `--purge-state` for the matching `.metaensemble/` directory. For a full local rollback after live testing, run `metaensemble reconcile --older-than-minutes 0` first so Runs still pending are written to the Ledger (as `unknown`, with their last report where they gave one), then run `metaensemble unadopt --purge-state` from the project root and `metaensemble user-teardown --purge-state` from anywhere. `metaensemble export-agents` reverse-converts MetaEnsemble Roles back to Claude Code agent files, even when the install's backups directory is missing. Every contract above is tested.

Starter packs (`--pack ml`, `--pack web`, `--pack data`) are planned for a future release.

If your project lives in an iCloud-synced directory (e.g., `~/Desktop/` with iCloud Desktop & Documents Sync enabled), consider excluding `.venv/` from iCloud sync. iCloud's conflict-resolution against rapid `pip install` file churn produces phantom duplicate files in `site-packages`; MetaEnsemble filters them correctly but they consume iCloud quota and slow installs. `metaensemble doctor` C11 surfaces this state as a WARN with remediation. The same caveat applies more strongly to `.metaensemble/state/`: when iCloud places `department.db` into a dataless placeholder state, SQLite's `open()` can fail intermittently and PreToolUse hooks surface as `Agent hook error` with no stderr. The robust fix is to host active MetaEnsemble projects outside iCloud-synced paths, or exclude the project from iCloud Drive. `metaensemble doctor` C4 names this cause when it detects the layout. See [USER-GUIDE.md — When something feels off](./docs/USER-GUIDE.md) for the troubleshooting recipe.

See [DEPLOYMENT.md](./docs/DEPLOYMENT.md) for the per-action behaviour and the full reference. See [ARCHITECTURE.md §4 — Portability](./docs/ARCHITECTURE.md) for the layering, merge order, and the hard rule that keeps Core project-agnostic.

---

## Reading the Ledger from any MCP client

The Ledger is institutional memory, and it should be readable from wherever you work. `metaensemble mcp-serve` exposes it over the Model Context Protocol (stdio): nine read-only tools (`recent_runs`, `runs_by_executor`, `runs_by_task`, `active_executors`, `executor_detail`, `outcome_counts`, `top_executors`, `window_burn`, `ledger_stats`) plus a `ledger://stats` resource. There is no write surface — the server opens SQLite in `mode=ro`, so no client can mutate the memory it reads.

The MCP SDK is an optional dependency; the default install carries nothing extra:

```bash
pip install 'metaensemble[mcp]'
```

The server resolves the Ledger the way the CLI does: `METAENSEMBLE_STATE_DIR` if set, else the adopted project the working directory belongs to. Point any MCP client at it with a standard directory-format entry. For Claude Code, in the project's `.mcp.json`:

```json
{
  "mcpServers": {
    "metaensemble-ledger": {
      "command": "metaensemble-mcp"
    }
  }
}
```

For clients that don't run servers from your project directory (Claude Desktop, Gemini CLI, an IDE), pin the project explicitly:

```json
{
  "mcpServers": {
    "metaensemble-ledger": {
      "command": "metaensemble-mcp",
      "env": {
        "METAENSEMBLE_STATE_DIR": "/path/to/your-project/.metaensemble/state"
      }
    }
  }
}
```

Three caveats travel with what the server returns, stated in the server instructions: counts are dispatched Runs only (work continued inside a resumed session stamps no row); window burn is project-scoped Ledger tokens for a 5-hour bucket — never a share of a plan or subscription; and a Run's `outcome` of `ok` is what the agent reported, checked only when its `verified_state` is `verified`. Outside an adopted project every tool answers with an empty result, and `ledger_stats` says why.

---

## Status

v0.4.0. Shipped and tested:

- Typed substrate: Manifest YAML validated at dispatch, the Ledger in SQLite, and an optional Brief JSON format.
- An adoption record per project, one rule every hook and command uses to find its project, and no project state written anywhere else.
- Lifecycle hooks for SessionStart, PreToolUse, PostToolUse and PostToolUseFailure, Write/deliverable-sync, file-tool provenance, SubagentStart, SubagentStop, Stop and SessionEnd, with command-injection invariants enforced by an audit test.
- Evidence-based recording. A Run is written once: from the dispatch's own result, or when the runtime no longer lists a background agent, or when the session is seen to end. Only a delivered result or a confirmed stop says a Run completed. A Run whose end was not observed is recorded as `unknown` or `interrupted`, with what it last reported kept beside it, never as a guess. The same record results whatever order the events are handled in, and a result delivered twice is never given to another dispatch. A token figure is the whole Run only when the Run was seen to end, the agent's own transcript shows its last message, and the dispatch result does not report other figures. Otherwise it is marked as a floor. A report handed back through the hand-back tool is the report that is saved.
- Principal-facing surface: seven slash commands plus CLI subcommands including `metaensemble setup`, `user-setup`, `adopt`, `unadopt`, `user-teardown`, `migrate`, `backup`, `restore`, `reconcile`, `decide`, `doctor`, `eval`, `stats`, and `projects`.
- Read-only MCP server over the Ledger (`metaensemble mcp-serve` / `metaensemble-mcp`, optional `[mcp]` extra) so any MCP client can read Runs, Executors, and window burn.
- Multi-instance patterns (fanout / consensus / shadow / peer-review) with the `N ≥ 2` guard enforced deterministically by the PreToolUse marker hook.
- Installer with idempotent re-runs, explicit purge modes, and a residue report after every uninstall.
- Five-axis deliverable check on finished Runs: pytest (judged by its exit status), bandit, ruff, radon, and coverage for `.py` files, plus project-configured per-axis commands (`axis_commands` in `quality.yaml`) so other files are checked across the same axes. Each axis reports passed, failed, not run or disabled; quality runners ship in the `[test]` extras so CI runs the real tools.
- A record of the Principal's decisions at both gates (`decide`, `ledger decisions`). A dispatch the cost gate holds proceeds once the Principal chooses to let it; accepting a flagged Deliverable as it is is recorded as overriding the gate. The record cannot show who entered a choice: the Coordinator enters it on the Principal's word.
- Continuity: every Run's report saved in the project, a standing Executor handed its own history at dispatch, and `/relaunch` over the same record.
- Verified snapshots of the Ledger (`backup`, `restore`) and a resumable, reversible migration from earlier versions (`migrate`).
- Ledger field completeness — every documented Ledger field (Role version, model, tool use, files touched, output, gate state, review findings) is a column with an assertion test.
- Evaluation harness under `evals/` with replay/smoke/full tiers, Wilson confidence intervals, and `pass@budget` / `quality_per_1k_tokens` / `orchestration_overhead_ratio` metrics. The full tier runs Suite-A software tasks live in sandboxed per-run workspaces with graded acceptance and honest cell isolation; the first calibration cycle, run on v0.3.0, is checked in at `evals/reports/20260704T140844Z-full.md`. Domain-classification calibration still requires an independently labeled set.

**Runtime compatibility.** The hooks read events the runtime sends. Their order and fields were observed on Claude Code 2.1.334 and 2.1.337, and this version was tested on 2.1.337. Support is decided by what an event carries, not by the version number: on another version the hooks behave the same way, and where an event does not carry what they read, the Run is recorded as `unknown` and nothing is guessed. `metaensemble doctor` reports the runtime version your recorded Runs came from.

v0.4.0 is feedback-first. Issues are welcome; see [CONTRIBUTING.md](./CONTRIBUTING.md) to get started.

See [PERFORMANCE.md](./docs/PERFORMANCE.md) for the engineering contract and benchmark numbers, [SYSTEM-CARD.md](./docs/SYSTEM-CARD.md) for known limitations and intended-use boundaries, and [SECURITY.md](./SECURITY.md) for the trust model.
Release publication is gated by [RELEASE-CHECKLIST.md](./docs/RELEASE-CHECKLIST.md).

---

## Where to start

- **[ARCHITECTURE.md](./docs/ARCHITECTURE.md)** — the layered design, the data model, the lifecycle, what MetaEnsemble is and is not.
- **[USER-GUIDE.md](./docs/USER-GUIDE.md)** — a friendly Principal guide for day-one users.
- **[PERFORMANCE.md](./docs/PERFORMANCE.md)** — the binding engineering contract: token budgets, time budgets, query rules, and CI-gated benchmarks. Required reading before changing performance-sensitive code.
- **[RELEASE-CHECKLIST.md](./docs/RELEASE-CHECKLIST.md)** — artifact, security, installer, and live-eval gates for publishing a release.
- **[GLOSSARY.md](./docs/GLOSSARY.md)** — every term defined precisely, every analog named.

---

## Operating principles

Three values drive every design choice in MetaEnsemble:

1. **Conserve the budget.** The constraint is window exhaustion, not dollars. Per-Executor model tiering and schema-driven handoffs that point at what to read are designed to fit more useful work in fewer tokens. What that costs in practice is measured, and stated above.
2. **Move fast.** Parallel dispatch is a primitive, not a workaround. Hooks fire on lifecycle events automatically. The Principal never types boilerplate.
3. **Hold the line on quality.** Speed and budget never come at the cost of standards. The schema layer enforces correctness; the Ledger enforces accountability; the Deliverable channel preserves institutional memory at full fidelity.

If a proposed feature compromises any of these three, it does not ship.
