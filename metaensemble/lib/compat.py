"""Which runtime versions this release was tested on.

The hooks read events the runtime sends: the order they arrive in and the
fields they carry. Those were observed on the versions listed here, and this
release recorded a dispatch of each kind there. They were also observed on
2.1.334, where earlier builds of this release ran.

Support is decided by what an event carries, not by the version number. On a
version that is not listed the hooks run exactly the same way: an event that
carries the fields they read is recorded as on a tested version, and a Run
whose events lack one is recorded as `unknown`, with nothing guessed. A
version is never refused, and never recorded more cautiously only because it
is new. Every Run records the runtime version that produced it, and
`metaensemble doctor` shows that version against this list.
"""
from __future__ import annotations

RUNTIME_NAME = "Claude Code"
TESTED_RUNTIME_VERSIONS: tuple[str, ...] = ("2.1.337",)


def _line(version: str) -> tuple[str, ...]:
    return tuple(version.strip().split(".")[:2])


def same_release_line(version: str) -> bool:
    """True when `version` shares its first two parts with a tested version."""
    return any(_line(version) == _line(tested) for tested in TESTED_RUNTIME_VERSIONS)
