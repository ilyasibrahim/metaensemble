# MetaEnsemble Security Posture

MetaEnsemble runs entirely on the Principal's machine — there is no
hosted service, no shared backend, no third-party data store. The
security surface is therefore the local one: hooks that read and mutate
files under the Principal's `~/.metaensemble/` and `<project>/.metaensemble/`
trees, and integration with the agent runtime's settings.json.

This document names the trust boundaries, the assets each hook can touch,
and the engineering invariants the test suite enforces against the hook
source code.

## Trust boundaries

| Boundary | Trusted | Not Trusted |
|---|---|---|
| MetaEnsemble core (`metaensemble/`) | Yes, code review + tests. | — |
| The Principal's `~/.metaensemble/` (Roles, vendored runtime at `runtime/` plus history under `runtime-versions/`, budgets, rate-limit cache). | Yes. The Principal owns this directory by construction. | — |
| `<project>/.metaensemble/` of a project the Principal adopted on this machine | Yes. The Principal opted in via `metaensemble setup` or `metaensemble adopt`. Adopting is the trust decision: from then on the hooks act in the folder, and the deliverable check runs the project's test suite and any commands listed under `axis_commands` in `<project>/.metaensemble/quality.yaml`, as the Principal. | — |
| `<project>/.metaensemble/` of a folder the Principal has **not** adopted on this machine | No. | The hooks do nothing there, whatever the folder contains. An `adoption.json` that arrived with the folder (a cloned repository, a copied project) is not acted on: an adoption counts only if the Principal's own list at `~/.metaensemble/adopted-projects.json`, which only `adopt`, `init` and `migrate` write, names this folder for it. The list holds the folder each adoption was made in, so a record copied out of a project the Principal did adopt gives the copy nothing, and a project that was moved is not acted on until `adopt` is run where it now is. Session start and `metaensemble doctor` say when a folder carries such a record, and name the folder it was made for. A session in a linked git worktree acts for the project the worktree belongs to, and only when the project's own git data names that worktree: a `.git` file that points into an adopted project gives its folder nothing. |
| `install-decisions.yaml` | Trusted only if the Principal wrote/reviewed it. | `adopt` honors the file it finds, prints which file it used, and `adopt --dry-run` shows every action it would take. A repository can ship a pre-populated file, so read it, and the project's `quality.yaml`, before adopting a repository you did not author. |
| The agent runtime's `settings.json` | Yes, the Principal owns it. The installer reads and writes it via JSON parse + targeted merge; user keys are preserved verbatim. | — |
| Subagent outputs (tool_response, transcript JSONL) | Partial. The Ledger records what was returned and the report is saved as a file; nothing is executed from the response. | Returned shell snippets and code blocks are inert until the Principal runs them. What an Executor *wrote into the project* is a different matter: in an adopted project the deliverable check runs the test suite, which executes project code, including code the Executor just wrote. That is the purpose of the check, and it runs with the Principal's permissions. Disable the correctness axis in `quality.yaml` for a project where that is not acceptable. |

## Asset inventory per hook

The lifecycle hooks under `metaensemble/hooks/` each touch a small, named set
of paths. The audit test
(`metaensemble/tests/test_hook_security_invariants.py`) keeps this table true.

| Hook | Reads | Writes | Executes |
|---|---|---|---|
| every hook | The adoption record at or above the working directory, and the Principal's list of adoptions | Nothing, when the folder is not an adopted project | None |
| `session_start.py` | Ledger DB, `pending/` records, the runtime's transcripts for the Runs it closes, runtime rate-limits feed | Run rows, as `unknown`, for other sessions' Runs whose records passed the retention horizon; removes their pending records | None |
| `pre_task.py` | Ledger DB, Manifest YAML at the path the prompt names, budgets.yaml | Pending-Run record, notify/blocks sentinels under `.metaensemble/state/`, the session's entry under `~/.metaensemble/state/sessions/` | None |
| `post_task.py` | Ledger DB, pending record, Manifest YAML, the runtime's transcripts for the session and the subagent, the files the Run touched | Run row; the Run's report under the project's report root; removes the pending record. Before that: the subagent's id and a handed-back report on the pending record, or under `pending/unmatched/` while the Run they belong to is not yet known | The deliverable check (below), for a dispatch the session waited on |
| `subagent_start.py` | Ledger DB, pending records | Nothing (returns a short history as context for the subagent) | None |
| `subagent_stop.py` | Pending record, the subagent's transcript, the files the Run touched | The stop observation (with whether the runtime's list of work in flight showed the agent) and the check's result, on the pending record, or the stop under `pending/unmatched/` while its Run is not yet known | The deliverable check (below), for a background agent |
| `file_event.py` | Pending records, file-tool payload paths, the tail of the current transcript (text the Principal typed only) | File-tool events by agent id under `.metaensemble/state/file-events/`. It also refuses an Executor's write that resolves outside the project root, except under the system's temporary directories and the runtime's own state for the project under `~/.claude/projects/` | None |
| `deliverable_sync.py` | Output of the runtime's Write tool | `deliverables_index.jsonl` | None |
| `session_summary.py` | Ledger DB, pending records, the runtime's transcripts for the session and its subagents, the files the Runs touched, runtime rate-limits feed | Run rows for this session's finished Runs; removes their pending records; a note on the pending record of an agent the runtime lists: that the list has shown it, and that it was listed after a stop of it was seen | The deliverable check, only for a stop that was handled before its launch was recorded |
| `session_end.py` | Ledger DB, pending records, the runtime's transcripts for the session and its subagents, the files the Runs touched | Run rows for the session's remaining Runs; removes their pending records | None |

**The deliverable check** runs `pytest` (under `coverage` when installed), `bandit`, `ruff` and `radon` on the project, plus any command listed under `axis_commands` in the project's `quality.yaml`. Commands are split into an argument list and run without a shell, in the project root, with a timeout. The test suite and the configured commands execute project code by design. They run only in a project the Principal adopted on this machine.

The maintenance commands (`migrate`, `backup`, `restore`) are run by the Principal, not by a hook. They write under `<project>/.metaensemble/` (snapshots, the migration journal, the adoption record) and to the Principal's list of adoptions.

## Engineering invariants (enforced by tests)

The hook-security audit test
(`metaensemble/tests/test_hook_security_invariants.py`) scans every file under
`metaensemble/hooks/` and fails on regression of any of these patterns:

| Invariant | Why it matters |
|---|---|
| `subprocess.run(..., shell=True)` is never used. | A True shell makes hook input susceptible to shell injection. We pass argv lists instead. |
| `yaml.load(...)` is never used; `yaml.safe_load` only. | `yaml.load` instantiates arbitrary Python objects; `safe_load` is restricted to scalars and containers. |
| `os.system(...)` is never used. | Same reason as `shell=True`: a True shell expands metacharacters. |
| `eval(...)` and `exec(...)` are not present. | Either turns text into code. |
| Every JSON parse is wrapped in `try/except` that handles `json.JSONDecodeError`. | A malformed transcript line must not crash a hook. |
| Every file write targets a path inside `~/.metaensemble/`, `<project>/.metaensemble/`, `<home>/.claude/`, or the project's report root. | Hooks must not write outside their own state and the Principal-configured runtime directory. The report root (`report_root` in `install-decisions.yaml`, by default `.metaensemble/reports`) is where a Run's delivered report is saved, and it is always inside the adopted project. |

Run the audit:

```bash
pytest metaensemble/tests/test_hook_security_invariants.py -v
```

The audit is part of the default `pytest` run, so any regression is
caught on PR.

## Failure modes acknowledged out of scope

- **Malicious agent runtime.** MetaEnsemble trusts the runtime that
  invokes its hooks. A compromised runtime can do anything the Principal
  could do; MetaEnsemble does not defend against that boundary.
- **Malicious Principal.** The Principal owns the local runtime. MetaEnsemble
  records what they do; it does not prevent them from doing it.
- **Filesystem races.** Hooks are short-lived and idempotent: pending
  records are written atomically and a Run is inserted once. Several
  sessions in one project on one machine are handled. One project's
  Ledger shared between machines is not a supported configuration.
- **A hostile project the Principal chose to adopt.** Adoption is the
  trust decision. After it, the project's `quality.yaml` commands and
  its test suite run with the Principal's permissions. MetaEnsemble
  does not sandbox them.

## Roadmap items

- **Signed install plans.** A `signature.yaml` shipped under
  `<project>/.metaensemble/` would let the installer verify that an
  adopted project's pre-populated decisions came from a trusted
  source before applying them. Until that ships, the Principal's
  edit-then-apply step is the trust gate.
- **Per-Executor permission scopes.** Today every Executor inherits the
  Principal's runtime permissions. A future protocol would let the
  Manifest declare a narrower tool-set per Executor and have the
  PreToolUse hook enforce it. This requires runtime-side cooperation
  that does not yet exist in Claude Code.
- **Audit log signing.** The Ledger is a plain SQLite database.
  Append-only signed logs are a future hardening step; the
  application-side invariant ("never `UPDATE` a Run row") is already
  enforced, but a malicious local actor can still rewrite the file.

## Reporting

Security issues found in MetaEnsemble core should be reported by opening
an issue on the project repository and tagging it `security`. There is no
public-facing service to disclose against; the Principal's machine is the
trust boundary, and patches land via the normal review process.
