# MetaEnsemble Release Checklist

This checklist is the gate for publishing a release to PyPI (current: `0.4.0`). It exists to
close the gap between "the source tree passes tests" and "the artifact
strangers install is the artifact we meant to ship."

## Required Before Publish

1. Build and test the wheel in a clean environment:

   ```bash
   python -m build
   python -m venv /tmp/metaensemble-wheel-smoke
   /tmp/metaensemble-wheel-smoke/bin/python -m pip install dist/metaensemble-0.4.0-py3-none-any.whl
   /tmp/metaensemble-wheel-smoke/bin/metaensemble --help
   /tmp/metaensemble-wheel-smoke/bin/metaensemble eval --tier replay --cells all
   ```

2. Run the installed-CLI smoke from the development checkout before
   trusting any live local verification:

   ```bash
   ./scripts/verify-installed-cli.sh
   ```

   This rebuilds the wheel, force-reinstalls it into the active Python,
   then runs the installer/doctor smokes from outside the repo with a
   temporary `HOME`. It specifically guards against source-backed tests
   passing while the local console script still imports stale
   `site-packages` code.

3. Run the full test matrix on the lowest supported Python and current
   Python. `pyproject.toml` declares `requires-python = ">=3.10"`, so
   Python 3.10 is the compatibility floor:

   ```bash
   python3.10 -m venv /tmp/metaensemble-py310
   /tmp/metaensemble-py310/bin/python -m pip install -e ".[test]"
   /tmp/metaensemble-py310/bin/python -m pytest
   ```

4. Run static and advisory checks:

   ```bash
   python -m ruff check metaensemble evals scripts
   python -m bandit -q -r metaensemble -x metaensemble/tests
   python -m pip list --format=freeze --exclude-editable \
     --exclude pip --exclude setuptools --exclude wheel \
     > /tmp/metaensemble-installed.txt
   python -m pip install pip-audit
   python -m pip_audit --requirement /tmp/metaensemble-installed.txt --no-deps --disable-pip
   ```

   The advisory check judges the packages that installing the project
   brought in. Write the list before `pip-audit` is installed: the audit
   tool's own dependencies and the packaging tools that came with Python
   (pip, setuptools, wheel) are not this project's.

5. Exercise installer lifecycle end to end in environments that resemble
   first-time users:

   ```bash
   metaensemble user-setup --layout namespaced
   metaensemble adopt /path/to/throwaway/project
   metaensemble doctor
   metaensemble unadopt /path/to/throwaway/project --purge-state
   metaensemble user-teardown --purge-state
   ```

   Run this once on a throwaway macOS user account and once in a fresh
   Linux container or VM. Do not rely only on unit tests for this gate,
   because the installer writes user-level Claude Code configuration.

   While the throwaway project is adopted, confirm the adoption boundary
   with the installed launcher, not the source tree. Drive one dispatch's
   hooks from a subfolder of the project and one from a folder outside
   it, and check that the first is recorded in the project, that no
   `.metaensemble/` appears in the subfolder, and that the second writes
   nothing under that folder.

6. Exercise the upgrade path from the previous release. In a clean
   environment, install the previous release, adopt a throwaway project
   and record a Run with it. Then install this build and run:

   ```bash
   metaensemble user-setup --layout namespaced
   metaensemble migrate /path/to/throwaway/project --dry-run
   metaensemble migrate /path/to/throwaway/project
   metaensemble migrate /path/to/throwaway/project          # must report nothing to do
   metaensemble doctor
   metaensemble migrate /path/to/throwaway/project --rollback
   ```

   After the rollback, reinstall the previous release and confirm it
   reads the Ledger and appends to it. A migration that cannot be rolled
   back to a state the previous release reads does not ship.

7. Record the runtime version the release was tested on. Run one
   foreground and one background dispatch on the current Claude Code,
   confirm each produces one Run with the expected `end_evidence`, and
   set `TESTED_RUNTIME_VERSIONS` in `metaensemble/lib/compat.py`, the
   README and the system card to that version.

8. Run a small live evaluation before making any quality-per-token claim:

   ```bash
   metaensemble eval --tier full --allow-live --cells all --seeds 1 --budget-usd 0.30
   ```

   The system card must link the generated report and state the exact
   cells, task count, model IDs when available, observed tokens, skipped
   fixtures, and whether any baseline-superiority claim is justified.
   If the run is smaller than 20 live tasks, keep the README and system
   card in workflow/accountability language only.

9. Publish release integrity data:

   ```bash
   shasum -a 256 dist/metaensemble-0.4.0*
   ```

   Publish SHA256 digests next to the release artifacts. Prefer Sigstore
   signing when the publishing environment has trusted identity available.

   PyPI publication runs through `.github/workflows/release.yml` using
   Trusted Publishing (OIDC, environment `pypi`) — no API token is stored
   anywhere. The workflow rebuilds the artifacts from the tagged commit,
   `twine check`s them, smoke-installs the wheel into a clean venv (CLI
   entry point + eval replay tier), and prints digests before uploading.
   It fires on release publication, or on demand for an existing tag:
   `gh workflow run release.yml -f tag=v<version>`.

10. Verify PyPI from a new virtual environment after upload:

   ```bash
   python -m venv /tmp/metaensemble-pypi-smoke
   /tmp/metaensemble-pypi-smoke/bin/python -m pip install metaensemble==0.4.0
   /tmp/metaensemble-pypi-smoke/bin/metaensemble --version
   /tmp/metaensemble-pypi-smoke/bin/metaensemble eval --tier replay --cells all
   ```

## CI Gates

The GitHub Actions matrix runs Python 3.10, 3.11, 3.12, and 3.13. It
also builds the wheel, installs it in a clean venv, verifies the console
entry point, runs replay from the installed artifact, runs `pip-audit`
on the packages the install brought in, and prints the wheel SHA256
digest.

## Claim Discipline

For `0.4.0`, public copy may claim:

- persistent Executor identity, with a standing Executor handed its own
  Run history when it is dispatched again
- typed Manifests, validated before the dispatch runs
- append-only Ledger records, written once on evidence of how the Run
  ended, with reported, runtime and verified outcomes kept apart
- that the hooks act only in a project adopted on the machine
- local cost gating: a dispatch the gate judges costly, irreversible or
  new is held, and proceeds once on the Principal's recorded choice
- a record of what the Principal chose at each gate, and of whether the
  choice let through something the gate had held
- five-axis deliverable checks that report each axis as passed, failed,
  not run or disabled: built-in Python runners for `.py` files, and
  project-configured `axis_commands` for other files
- verified snapshots of the Ledger, and a reversible migration from the
  previous release
- project memory surfaces recorded at adoption and handed to Manifests as
  typed `role: memory` pointers
- blocked dispatches delivered through the runtime's native permission surface
- replay/smoke/full evaluation harness mechanics

Additionally claimable since the 2026-07-04 full-tier calibration
(`evals/reports/20260704T140844Z-full.md`, checked in), with its exact
scope — 8 single-context software tasks, USD 0.60/run cap, 5 seeds,
`claude-sonnet-5` executor:

- acceptance-quality parity between `MM_full` and strong single-agent
  baselines at a measured 1.55× token premium (D-8 pass, D-9 fail)
- every protocol primitive is load-bearing: ablating the Manifest,
  quality gate, or Ledger degrades both pass@budget and raw quality
- the full protocol more than doubles the runtime's default-subagent
  baseline among delegating regimes

The calibration figures above were measured on `0.3.0` and have not
been re-run. Public copy states that wherever it quotes them.

Public copy must NOT claim quality-per-token superiority over a strong
single-agent baseline (measured and not supported for the tested task
class), nor routing accuracy, consensus reliability, cost-gate
calibration, or any beyond-one-context behavior — none of those are
measured. It must NOT claim:

- that a Brief is required, validated or recorded: it is an optional
  convention
- that the Ledger can be rebuilt from a second copy: there is one store,
  and `metaensemble backup` is how it is protected
- that an `ok` Run was checked, unless its `verified_state` is `verified`
- behavior on a Claude Code version other than the tested one, beyond
  "a Run whose events do not carry what the hooks read is recorded as
  `unknown`"
- that the record of a decision shows who entered it: the Coordinator
  enters it on the Principal's word
- that the cost gate sees the commands an Executor goes on to run: it
  judges dispatches
- that peer review of irreversible work is enforced: it is a rule of the
  Coordinator's protocol, and no hook checks that one took place
- that a window budget caps what a Run spends: it is checked before a
  dispatch starts, and what the Run then spends is recorded
