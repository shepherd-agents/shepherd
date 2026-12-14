"""Assemble the prepared runtime from selected layers; no host capture, no byte modification.

The image is the pinned upstream interpreter layer (``runtime/``), the runtime distributions
selected from this environment (``packages/``), the fixed declaration worker (``worker/``) and, on
Linux, the host's glibc loader, libraries and CA bundle (``runtime/lib``, ``runtime/certificates``).
Every file is copied byte for byte from a verified source. Nothing is relocated or re-signed, and
no submitted task input is imported or inspected.
"""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core.file_images import CapturedFileImage, FileImageManifest, capture_file_image
from vcs_core.runtime_api import trusted_host_file_io

from shepherd_dialect.workspace_control._linux_runtime import copy_linux_system_files, resolve_linux_system_files
from shepherd_dialect.workspace_control._runtime_packages import copy_runtime_packages, select_runtime_packages
from shepherd_dialect.workspace_control.prepared_admin import LINUX_PROFILE, PROFILE
from shepherd_dialect.workspace_control.prepared_task_records import validate_prepared_platform
from shepherd_dialect.workspace_control.runtime_release import copy_interpreter_layer, current_release

if TYPE_CHECKING:
    from collections.abc import Callable

INTERPRETER = "runtime/bin/python3.12"
BOOTSTRAP = "worker/declaration_worker.py"
TASK_ROOT = "task"
STDLIB_ROOTS = ("runtime/lib/python3.12", "runtime/lib/python3.12/lib-dynload")
PACKAGES_ROOT = "packages"
#: Recorded in each new artifact and honoured as recorded at launch. The task root comes first, as
#: a script directory does, then the standard library, then the runtime packages. Neither shadowing
#: direction is reachable: ``validate_task_import_names`` refuses a task top-level name that
#: repeats the standard library or a runtime package, and package selection refuses a package
#: named like the standard library.
IMPORT_PATHS = (TASK_ROOT, *STDLIB_ROOTS, PACKAGES_ROOT)
#: Names that are never a task's: the worker and runner execute as ``__main__``.
_RESERVED_NAMES = frozenset({"__main__"})


def runtime_platform() -> dict[str, str]:
    """The pinned release's platform facts; this environment must match its wheel ABI.

    The interpreter comes from the pinned release, but the packages are this environment's
    installed wheels, so registration requires CPython 3.12 on the release's OS and architecture.
    """
    release = current_release()
    if platform.python_implementation() != "CPython" or sys.version_info[:2] != (3, 12):
        raise ValueError("prepared registration selects installed CPython 3.12 wheels; use a CPython 3.12 environment")
    data = {
        "os": release.os,
        "arch": release.arch,
        "implementation": "CPython",
        "python_version": release.python_version,
        "abi": release.abi,
        "system_profile": LINUX_PROFILE if release.os == "linux" else PROFILE,
    }
    validate_prepared_platform(data)
    return data


def importable_names(manifest: FileImageManifest, root: str) -> frozenset[str]:
    """Top-level module names that the directory ``root`` exposes on ``sys.path``, from paths alone.

    A directory with an identifier name is a regular or namespace package; a file is a module when
    it is ``name.py``, ``name.pyc`` or an extension, tagged or bare: ``name.<tag>.so``, ``name.so``,
    ``name.<tag>.pyd`` or ``name.pyd``. On the supported CPython 3.12 hosts the interpreter's
    extension suffixes are ``.cpython-312-<platform>.so``, ``.abi3.so`` and bare ``.so``; treating
    every ``.so``/``.pyd`` ending as an extension of ``name`` over-approximates them, which only
    widens a refusal. Nothing is read or imported, so the rule is the same for verified stored
    manifests and freshly captured ones.
    """
    prefix = root + "/"
    names: set[str] = set()
    for entry in manifest.entries():
        path = entry["path"]
        if not path.startswith(prefix) or "/" in path[len(prefix) :]:
            continue
        stem, _dot, rest = path[len(prefix) :].partition(".")
        if not stem.isidentifier():
            continue
        if entry["kind"] == "directory":
            if not rest:
                names.add(stem)
        elif rest in ("py", "pyc", "so", "pyd") or rest.endswith((".so", ".pyd")):
            names.add(stem)
    return frozenset(names)


def validate_task_import_names(runtime: FileImageManifest, task: FileImageManifest) -> None:
    """Refuse a task image whose top-level module names repeat the standard library or runtime packages.

    Checked over manifest paths before registration stages anything, and again at every run
    admission, so an artifact recorded before this rule refuses rather than running with a
    shadowed module. No submitted source is imported. Built-in and frozen modules have no file in
    the runtime, so ``sys.stdlib_module_names`` supplies them; registering and executing hosts are
    CPython 3.12, like the pinned interpreter.
    """
    stdlib = set(sys.stdlib_module_names) | _RESERVED_NAMES
    for root in STDLIB_ROOTS:
        stdlib |= importable_names(runtime, root)
    packages = importable_names(runtime, PACKAGES_ROOT)
    for name in sorted(importable_names(task, TASK_ROOT)):
        if name in stdlib:
            raise ValueError(
                f"task module name {name!r} is a Python standard-library or reserved module name; rename the task module"
            )
        if name in packages:
            raise ValueError(f"task module name {name!r} is a package of the prepared runtime; rename the task module")


def assemble_preparation_runtime(destination: Path) -> CapturedFileImage:
    """Assemble the runtime image into a fresh caller-owned ``destination`` and capture it."""
    return _assemble(destination, runtime_platform(), lambda _stage: None)


def _assemble(destination: Path, facts: dict[str, str], start: Callable[[str], None]) -> CapturedFileImage:
    """Share the exact assembly path with diagnostics. Stage notices run outside the I/O guard."""
    if destination.exists():
        raise ValueError("runtime assembly requires a fresh destination")
    start("runtime-packages")
    selection = select_runtime_packages()
    # Stage callbacks and distribution metadata must stay outside the guarded
    # copy. Report a layer failure only after normal I/O classification resumes.
    layer_copied = False
    try:
        with trusted_host_file_io():
            destination.mkdir(parents=True)
            copy_interpreter_layer(destination / "runtime")
            layer_copied = True
            copy_runtime_packages(selection, destination / "packages")
    except Exception:
        if not layer_copied:
            start("interpreter-layer")
        raise
    start("runtime-assembly")
    # Resolution runs ldd over the image's own ELF files; it stays outside the guard.
    system = resolve_linux_system_files(destination) if facts["system_profile"] == LINUX_PROFILE else None
    with trusted_host_file_io():
        if system is not None:
            copy_linux_system_files(destination, system)
        _finish_assembly(destination)
    return capture_file_image(destination)


def _finish_assembly(destination: Path) -> None:
    bootstrap = destination / BOOTSTRAP
    bootstrap.parent.mkdir()
    shutil.copyfile(Path(__file__).with_name("declaration_worker.py"), bootstrap)
    for path in (destination, *destination.rglob("*")):
        if path.is_symlink():
            raise ValueError("runtime assembly encountered a link")
        path.chmod(0o755 if path.is_dir() else 0o444)
    (destination / INTERPRETER).chmod(0o555)
    if (destination / "runtime/lib/ld-linux-aarch64.so.1").exists():
        (destination / "runtime/lib/ld-linux-aarch64.so.1").chmod(0o555)
