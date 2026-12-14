"""Select the prepared runtime's packages from the running environment's installed distributions.

The distribution list is the lock closure of ``shepherd-dialect`` plus the ``shepherd`` facade,
which the declaration worker imports. ``integration-tests/test_runtime_layers.py`` keeps it equal
to ``uv.lock``. Selection copies bytes and never edits them: a regular installation contributes
exactly the files its ``RECORD`` lists, each checked against the recorded size and SHA-256; an
editable workspace package contributes its source root. Nothing is imported to find a package.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

#: The ``uv.lock`` closure of ``shepherd-dialect`` on the supported platforms (``colorama`` is
#: Windows-only). ``psutil`` is deliberately absent: vcs-core imports it optionally.
RUNTIME_DISTRIBUTIONS = (
    "annotated-types",
    "cffi",
    "click",
    "commons-vcs",
    "pycparser",
    "pydantic",
    "pydantic-core",
    "pygit2",
    "shepherd-core",
    "shepherd-dialect",
    "shepherd-kernel-v3-reference",
    "shepherd-runtime",
    "shepherd2",
    "tomli-w",
    "typing-extensions",
    "typing-inspection",
    "vcs-core",
)
#: Distributions whose own files the runtime needs without their requirements.
FACADE_DISTRIBUTIONS = ("shepherd",)
# The public artifact owns these same modules in one real distribution. This does
# not add optional bundled packages to the prepared runtime's selected closure.
BUNDLE_MODULES = {
    "commons-vcs": "commons_vcs",
    "shepherd": "shepherd",
    "shepherd-core": "shepherd_core",
    "shepherd-dialect": "shepherd_dialect",
    "shepherd-kernel-v3-reference": "shepherd_kernel_v3_reference",
    "shepherd-runtime": "shepherd_runtime",
    "shepherd2": "shepherd2",
    "vcs-core": "vcs_core",
}


@dataclass(frozen=True)
class SelectedEntry:
    """One top-level entry of ``packages/``: an installed wheel's files or an editable source root."""

    distribution: str
    name: str
    source: Path
    #: ``(path relative to the installation root, urlsafe-base64 SHA-256, size)`` for regular
    #: installations; ``None`` for an editable source root, which has no recorded hashes.
    files: tuple[tuple[str, str, int], ...] | None

    @property
    def module(self) -> str | None:
        """The importable top-level name, or ``None`` for data such as ``pygit2.libs``."""
        if self.name.isidentifier():
            return self.name
        stem, _, rest = self.name.partition(".")
        return stem if stem.isidentifier() and rest.rsplit(".", 1)[-1] in {"py", "so", "pyd"} else None


def _editable_roots(distribution: importlib.metadata.Distribution) -> list[Path] | None:
    """Source roots of an editable installation, or ``None`` for a regular one."""
    try:
        direct = json.loads(distribution.read_text("direct_url.json") or "null")
    except ValueError as exc:
        raise ValueError(f"{distribution.metadata['Name']} has an unreadable direct_url.json") from exc
    if not (type(direct) is dict and type(direct.get("dir_info")) is dict and direct["dir_info"].get("editable")):
        return None
    roots = []
    hooks = False
    for file in distribution.files or ():
        if len(file.parts) == 1 and file.name.endswith(".pth"):
            for line in Path(str(file.locate())).read_text().splitlines():
                line = line.strip()
                hooks = hooks or line.startswith("import ")
                if line and not line.startswith(("#", "import ")):
                    root = Path(line)
                    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
                        raise ValueError(
                            f"{distribution.metadata['Name']} editable path {line!r} is not a real directory"
                        )
                    roots.append(root)
    if not roots and hooks:
        raise ValueError(
            f"{distribution.metadata['Name']} is an import-hook editable install, which the prepared runtime does not"
            " support; reinstall it in path mode (for example `uv pip install -e` with"
            " `--config-settings editable_mode=compat`) or as a regular wheel"
        )
    if not roots:
        raise ValueError(f"{distribution.metadata['Name']} is editable without a path-based .pth file")
    return roots


def _editable_entries(name: str, roots: list[Path]) -> list[SelectedEntry]:
    entries = []
    for root in roots:
        for child in sorted(root.iterdir()):
            if child.name.startswith(".") or child.name == "__pycache__" or child.suffix in {".egg-info", ".dist-info"}:
                continue
            if (child.is_dir() and child.name.isidentifier()) or (child.suffix == ".py" and child.stem.isidentifier()):
                entries.append(SelectedEntry(name, child.name, child, None))
    if not entries:
        raise ValueError(f"editable distribution {name} exposes no package")
    return entries


def _installed_entries(name: str, distribution: importlib.metadata.Distribution) -> list[SelectedEntry]:
    base = Path(str(distribution.locate_file("")))
    groups: dict[str, list[tuple[str, str, int]]] = {}
    record = distribution.read_text("RECORD")
    if record is None:
        raise ValueError(f"installed distribution {name} has no RECORD")
    # Distribution.files may omit missing files; use the original RECORD so the
    # copy verifier sees every selected path, including one removed after install.
    for row in csv.reader(io.StringIO(record), strict=True):
        if len(row) != 3 or not row[0]:
            raise ValueError(f"{name} has a malformed RECORD row")
        relative, digest, size = row
        file = PurePosixPath(relative)
        parts = file.parts
        top = parts[0]
        if top == "..":
            # Scripts and data installed beside site-packages are not part of the runtime.
            continue
        if top.endswith((".dist-info", ".data")) or (len(parts) == 1 and top.endswith(".pth")):
            continue
        if "__pycache__" in parts or file.name.endswith((".pyc", ".pyo")):
            continue
        if PurePosixPath(str(file)).is_absolute() or any(part in {"", ".", ".."} or "\\" in part for part in parts):
            raise ValueError(f"{name} RECORD names a path outside its installation root: {file}")
        if not digest.startswith("sha256=") or not size:
            raise ValueError(f"{name} file {file} has no recorded SHA-256 and size")
        groups.setdefault(top, []).append((str(PurePosixPath(*parts)), digest.removeprefix("sha256="), int(size)))
    if not groups:
        raise ValueError(f"installed distribution {name} exposes no package")
    return [SelectedEntry(name, top, base / top, tuple(sorted(rows))) for top, rows in sorted(groups.items())]


def _bundle_entries(names: tuple[str, ...]) -> dict[str, SelectedEntry]:
    """Resolve an unambiguous regular public bundle using its actual RECORD owner."""
    requested = set(names) & BUNDLE_MODULES.keys()
    if not requested:
        return {}
    try:
        bundle = importlib.metadata.distribution("shepherd-ai")
    except importlib.metadata.PackageNotFoundError:
        return {}
    for name in BUNDLE_MODULES:
        try:
            importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        raise ValueError(f"runtime installation mixes shepherd-ai and individual distribution {name}")
    if _editable_roots(bundle) is not None:
        raise ValueError("runtime public bundle must be a regular RECORD-backed installation")
    entries = {entry.name: entry for entry in _installed_entries("shepherd-ai", bundle)}
    selected = {}
    for name in requested:
        module = BUNDLE_MODULES[name]
        entry = entries.get(module)
        if (
            entry is None
            or entry.files is None
            or not any(path == f"{module}/__init__.py" for path, _, _ in entry.files)
        ):
            raise ValueError(f"runtime public bundle is missing package {module}")
        selected[name] = entry
    return selected


def select_runtime_packages(
    distributions: tuple[str, ...] = RUNTIME_DISTRIBUTIONS, facades: tuple[str, ...] = FACADE_DISTRIBUTIONS
) -> tuple[SelectedEntry, ...]:
    """Locate every runtime distribution's files; refuse a missing distribution or a name collision."""
    selected: dict[str, SelectedEntry] = {}
    bundled = _bundle_entries((*distributions, *facades))
    for name in (*distributions, *facades):
        if name in bundled:
            entries = [bundled[name]]
        else:
            try:
                distribution = importlib.metadata.distribution(name)
            except importlib.metadata.PackageNotFoundError as exc:
                raise ValueError(f"runtime distribution {name} is not installed in this environment") from exc
            roots = _editable_roots(distribution)
            entries = _editable_entries(name, roots) if roots is not None else _installed_entries(name, distribution)
        for entry in entries:
            if entry.module is not None and entry.module in sys.stdlib_module_names:
                raise ValueError(f"runtime distribution {name} provides {entry.module!r}, a standard-library name")
            if entry.name in selected:
                raise ValueError(f"{entry.name} is provided by both {selected[entry.name].distribution} and {name}")
            selected[entry.name] = entry
    return tuple(selected[name] for name in sorted(selected))


def runtime_modules(selection: tuple[SelectedEntry, ...]) -> tuple[str, ...]:
    """The importable top-level modules the selection provides."""
    return tuple(sorted({entry.module for entry in selection if entry.module is not None}))


def _recorded_digest(raw: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()


def copy_runtime_packages(selection: tuple[SelectedEntry, ...], destination: Path) -> None:
    """Copy the selection into a fresh ``destination``; an installed file that differs from its RECORD refuses."""
    destination.mkdir(parents=True)
    for entry in selection:
        if entry.files is None:
            if entry.source.is_symlink() or any(path.is_symlink() for path in entry.source.rglob("*")):
                raise ValueError(f"editable package {entry.name} contains links")
            target = destination / entry.name
            if entry.source.is_dir():
                shutil.copytree(entry.source, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copyfile(entry.source, target)
            continue
        base = entry.source.parent
        for relative, digest, size in entry.files:
            parts = PurePosixPath(relative).parts
            if PurePosixPath(relative).is_absolute() or any(part in {"", ".", ".."} for part in parts):
                raise ValueError(f"installed file {relative} of {entry.distribution} escapes its installation root")
            source = base / relative
            target = destination / relative
            try:
                info = source.lstat()
            except FileNotFoundError as exc:
                raise ValueError(f"installed file {relative} of {entry.distribution} is missing") from exc
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"installed file {relative} of {entry.distribution} is not a regular file")
            fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read(size + 1)
            if len(raw) != size or _recorded_digest(raw) != digest:
                raise ValueError(f"installed file {relative} of {entry.distribution} differs from its RECORD")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(raw)
