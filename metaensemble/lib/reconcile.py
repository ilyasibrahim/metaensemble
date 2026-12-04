"""`metaensemble reconcile`: a person closes pending Runs.

Releases before 0.4.0 swept every pending Run older than an hour at session
start and recorded it as `interrupted`. Age says nothing about whether a Run
is still going, so that sweep is gone. A pending Run is now written to the
Ledger only on evidence (see `lib/lifecycle.py`), and one with none stays
pending until the horizon passes.

This command is the manual path: the operator knows the Runs are over. A Run
that was seen to stop is written from the report of that stop; the rest are
recorded as `unknown`, because the operator knows they ended, not how. Either
way the end is recorded as "ended by" now, an upper bound.
"""
from __future__ import annotations

from metaensemble.lib.lifecycle import (  # noqa: F401  (re-exported for the CLI)
    REASON_OPERATOR,
    Written,
    settle_by_operator,
)
