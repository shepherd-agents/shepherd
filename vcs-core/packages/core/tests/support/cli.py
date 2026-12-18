"""Shared CLI helpers for vcs-core tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from click.testing import CliRunner
from vcs_core.cli import main

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest


def init_repo(runner: CliRunner, path: Path) -> None:
    """Initialize a vcs-core repo and fail loudly if setup breaks."""
    result = runner.invoke(main, ["init", str(path)])
    assert result.exit_code == 0, result.output


def stub_session_launch(monkeypatch: pytest.MonkeyPatch, launch: Callable[..., object], *, popen: bool = False) -> None:
    """Replace the shell or command launch while keeping Git discovery real."""
    name = "Popen" if popen else "run"
    original = getattr(subprocess, name)

    def dispatch(argv: list[str], *args: object, **kwargs: object) -> Any:
        if argv[:2] == ["git", "-C"]:
            return original(argv, *args, **kwargs)
        return launch(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, name, dispatch)
