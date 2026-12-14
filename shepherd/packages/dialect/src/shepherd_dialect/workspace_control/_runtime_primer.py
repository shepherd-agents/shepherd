"""The reviewed Shepherd imports used to warm a captured Python runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core.runtime_api import run_confined_runtime_probe

if TYPE_CHECKING:
    from pathlib import Path

_PRIMED_IMPORTS = ("ssl", "curses", "readline", "pygit2", "pydantic_core", "shepherd_dialect")


def prime_prepared_runtime(root: Path, profile: str) -> None:
    """Load the fixed Shepherd closure under the native preparation profile."""
    run_confined_runtime_probe(root, profile, _PRIMED_IMPORTS)
