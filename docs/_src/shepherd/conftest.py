"""Use the shim for prototype tests and a separate interpreter for the public examples."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_DOCS_SRC = Path(__file__).resolve().parent
for path in (_DOCS_SRC / "_sim", _DOCS_SRC):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


@pytest.fixture(scope="session")
def wheel_python() -> Path:
    """An explicitly requested installation must work. Docs-only builds may omit it."""
    override = os.environ.get("SHEPHERD_DOCS_PYTHON")
    python = Path(override or sys.executable).absolute()
    check = subprocess.run(
        [python, "-I", "-c", "import importlib.util, sys; sys.exit(importlib.util.find_spec('shepherd') is None)"],
        cwd=python.parent,
        check=False,
        capture_output=True,
        text=True,
    )
    if check.returncode and not override:
        pytest.skip("Set SHEPHERD_DOCS_PYTHON to the installed interpreter to run the public examples.")
    assert check.returncode == 0, f"No shepherd package in {python}: {check.stderr}"
    return python
