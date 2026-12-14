"""Fixed confined first load for a verified prepared runtime generation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from vcs_core._preparation_records import PREPARATION_PROFILES

_INTERPRETER = "runtime/bin/python3.12"
_IMPORT_PATHS = ("runtime/lib/python3.12", "runtime/lib/python3.12/lib-dynload", "packages")
_CODE = (
    "import sys,json,importlib;sys.path[:]=json.loads(sys.argv[1]);"
    "[importlib.import_module(name) for name in json.loads(sys.argv[2])]"
)


def run_confined_runtime_probe(root: Path, profile: str, imports: tuple[str, ...]) -> None:
    """Run a host-selected import probe inside the preparation read/execute jail."""
    if profile not in PREPARATION_PROFILES or not root.is_absolute() or root.is_symlink():
        raise ValueError("runtime primer requires a supported exact host profile and root")
    if not imports or any(
        type(name) is not str or not all(part.isidentifier() for part in name.split(".")) for name in imports
    ):
        raise ValueError("runtime primer requires explicit module names")
    paths = [str(root / path) for path in _IMPORT_PATHS]
    command = [str(root / _INTERPRETER), "-I", "-S", "-B", "-c", _CODE, json.dumps(paths), json.dumps(imports)]
    if profile == "linux-glibc-cpython312-nochild.v1":
        helper = Path(__file__).with_name("_preparation_linux.py")
        argv = [sys.executable, "-I", "-S", "-B", str(helper), str(root), json.dumps(command)]
    else:
        from vcs_core._preparation_supervisor import _profile

        argv = ["/usr/bin/sandbox-exec", "-p", _profile(str(root)), *command]
    result = subprocess.run(  # Fixed host-selected runtime; no submitted task imports.
        argv,
        cwd=root,
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("confined prepared runtime priming failed")
