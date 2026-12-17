"""`metaensemble reconcile`: a person closes pending Runs.

Releases before 0.4.0 swept every pending Run older than an hour at session
start and recorded it as `interrupted`. Age says nothing about whether a Run
is still going, so that sweep is gone. A pending Run is now written to the
Ledger only on evidence (see `lib/lifecycle.py`), and one with none stays
pending until the horizon passes.

This command is the manual path, for the Runs that will never produce
evidence. A person asking is not evidence of how a Run ended, or that it has:
every record closed here is `unknown`, and the time written is when the record
was closed. A Run that was seen to stop keeps the report of that stop and what
it reported.
"""
from __future__ import annotations

from metaensemble.lib.lifecycle import (  # noqa: F401  (re-exported for the CLI)
    REASON_OPERATOR,
    Written,
    settle_by_operator,
)
