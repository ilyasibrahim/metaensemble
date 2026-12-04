"""Which runtime versions this release was tested on.

The hooks read events the runtime sends: the order they arrive in and the
fields they carry. Those were observed on the versions listed here. On another
version the hooks still run. Where an event does not carry what they read, a
Run is recorded as `unknown` and nothing is guessed.
"""
from __future__ import annotations

RUNTIME_NAME = "Claude Code"
TESTED_RUNTIME_VERSIONS: tuple[str, ...] = ("2.1.334",)


def _line(version: str) -> tuple[str, ...]:
    return tuple(version.strip().split(".")[:2])


def same_release_line(version: str) -> bool:
    """True when `version` shares its first two parts with a tested version."""
    return any(_line(version) == _line(tested) for tested in TESTED_RUNTIME_VERSIONS)
