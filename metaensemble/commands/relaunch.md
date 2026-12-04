---
name: relaunch
description: Resume a past Executor by alias. Loads its recorded history and a summary of its last report into a fresh Run. Use --full for deep context restore.
---

When the Principal invokes `/relaunch <alias>` (e.g. `/relaunch arch-7b3`):

1. **Load the relaunch context.** Run the runner and read its output:

   ```bash
   "$HOME/.metaensemble/runtime/bin/me-run" relaunch <alias>
   ```

   Add `--full` if the Principal asked for the deep restore. The tool prints a Markdown context block: the Executor's identity, its recent Runs (how each ended, how far it was verified, where its report is), and a summary of its most recent report. With `--full` it adds a longer history and the report texts. If no Executor matches the alias, the tool exits non-zero with an explanatory message; relay it and stop.

2. **Compose the resumption prompt.** Combine the printed context with the new instruction the Principal just gave you. Point at reports by path; do not paste them.

3. **Dispatch under the same identity.** Spawn the Task and include a continuation marker in the prompt so the recording layer reuses the same Executor row rather than creating a new one:

   ```
   [continuing: <alias>]
   <the resumption prompt, in plain English>
   ```

   The PreToolUse hook reads the marker, resolves the existing Executor by alias, and records the new Run under that identity. The Executor is also handed a short history of its own Runs when it starts, so the prompt need not repeat it. From this point on, the dispatch proceeds exactly like any other Task.

4. **Synthesize.** After the new Run completes, return the Deliverable to the Principal as you would for any Dispatch.

See `ARCHITECTURE.md` §14 for the relaunch contract.
