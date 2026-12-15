"""Select only the first-party worker inputs from this Shepherd installation.

Installed files are checked against their owning RECORD while copying. An editable
source installation uses the same exact inventory with path-mode source roots.
No import, ambient dependency scan or package resolution supplies guest code.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from shepherd_dialect.workspace_control._worker_target import WORKER_STDLIB

_CONTROL = "shepherd_dialect/workspace_control"
# image path -> distribution member. Each file is copied without modification.
GUEST_FILES = {
    "worker/declaration_worker.py": f"{_CONTROL}/declaration_worker.py",
    "packages/shepherd/__init__.py": f"{_CONTROL}/_guest_api.py",
    "packages/shepherd_runtime/__init__.py": f"{_CONTROL}/_guest_package.py",
    "packages/shepherd_runtime/nucleus/__init__.py": f"{_CONTROL}/_guest_nucleus.py",
    "packages/shepherd_runtime/nucleus/handles.py": "shepherd_runtime/nucleus/handles.py",
    "packages/shepherd_dialect/__init__.py": f"{_CONTROL}/_guest_package.py",
    f"packages/{_CONTROL}/__init__.py": f"{_CONTROL}/_guest_api.py",
    **{
        f"packages/{_CONTROL}/{name}.py": f"{_CONTROL}/{name}.py"
        for name in (
            "_declaration_types",
            "_grant_values",
            "_prepared_json",
            "_prepared_task_runner",
            "_worker_target",
            "prepared_contracts",
            "prepared_types",
            "task_values",
            "task_wire",
        )
    },
}
_INDIVIDUAL = {
    "shepherd-dialect": "shepherd_dialect",
    "shepherd-runtime": "shepherd_runtime",
}
# Also reject ambiguous public installations where a separately installed
# controller component can change the module that actually runs this selector.
_COMPONENTS = (
    *_INDIVIDUAL,
    "shepherd",
    "shepherd-core",
    "shepherd-kernel-v3-reference",
    "commons-vcs",
    "shepherd2",
    "vcs-core",
)


@dataclass(frozen=True)
class SelectedEntry:
    """One verified source address and its target location in a fresh runtime."""

    target: str
    root: Path
    relative: str
    # SHA-256 (urlsafe base64) and recorded size. Editable sources have no RECORD inputs.
    expected: tuple[str, int] | None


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


def _installation() -> dict[str, importlib.metadata.Distribution]:
    """Resolve one public distribution, or matching individual workspace packages."""
    try:
        bundle = importlib.metadata.distribution("shepherd-ai")
    except importlib.metadata.PackageNotFoundError:
        bundle = None
    if bundle is not None:
        for component in _COMPONENTS:
            try:
                importlib.metadata.distribution(component)
            except importlib.metadata.PackageNotFoundError:
                continue
            raise ValueError(f"runtime installation mixes shepherd-ai and individual distribution {component}")
        if _editable_roots(bundle) is not None:
            raise ValueError("runtime public bundle must be a regular RECORD-backed installation")
        return {"shepherd-ai": bundle}
    try:
        installed = {name: importlib.metadata.distribution(name) for name in _INDIVIDUAL}
    except importlib.metadata.PackageNotFoundError as exc:
        raise ValueError(f"missing Shepherd worker source distribution: {exc}") from exc
    if len({dist.version for dist in installed.values()}) != 1:
        raise ValueError("runtime installation mixes Shepherd component versions")
    return installed


def _validate_path(relative: str) -> None:
    path = PurePosixPath(relative)
    if (
        not relative
        or not path.parts
        or path.is_absolute()
        or path.as_posix() != relative
        or ".." in path.parts
        or "\\" in relative
    ):
        raise ValueError(f"runtime file {relative} escapes its installation root or is not canonical")


def _members(
    distribution: importlib.metadata.Distribution,
    required: set[str],
) -> dict[str, tuple[Path, tuple[str, int] | None]]:
    editable = _editable_roots(distribution)
    selected: dict[str, tuple[Path, tuple[str, int] | None]] = {}
    if editable is not None:
        for relative in sorted(required):
            roots = [root for root in editable if (root / relative).is_file()]
            if len(roots) != 1:
                raise ValueError(f"expected one editable worker source for {relative}")
            selected[relative] = (roots[0], None)
        return selected
    record = distribution.read_text("RECORD")
    if record is None:
        raise ValueError("installed worker source distribution has no RECORD")
    root = Path(str(distribution.locate_file("")))
    for row in csv.reader(io.StringIO(record), strict=True):
        if len(row) != 3 or not row[0]:
            raise ValueError("malformed worker installation RECORD row")
        relative, digest, size = row
        if relative.startswith("../"):
            # Console scripts may legitimately be installed outside site-packages.
            continue
        _validate_path(relative)
        if relative in required:
            if relative in selected or not digest.startswith("sha256=") or not size.isdecimal():
                raise ValueError(f"missing or ambiguous RECORD identity for {relative}")
            selected[relative] = (root, (digest.removeprefix("sha256="), int(size)))
    missing = required - selected.keys()
    if missing:
        raise ValueError(f"installation RECORD is missing worker source {min(missing)}")
    return selected


def select_runtime_packages() -> tuple[SelectedEntry, ...]:
    """Locate the reviewed worker files, independently of controller dependency versions."""
    addresses = {}
    for name, dist in _installation().items():
        required = {
            path for path in GUEST_FILES.values() if name == "shepherd-ai" or path.startswith(_INDIVIDUAL[name] + "/")
        }
        for path in required:
            _validate_path(path)
        addresses.update(_members(dist, required))
    selected = []
    for target, source in sorted(GUEST_FILES.items()):
        _validate_path(target)
        top, module, *_ = PurePosixPath(target).parts
        if top == "packages" and module in WORKER_STDLIB:
            raise ValueError(f"worker package {module} is a standard-library name")
        root, expected = addresses[source]
        selected.append(SelectedEntry(target, root, source, expected))
    return tuple(selected)


def runtime_modules(selection: tuple[SelectedEntry, ...]) -> tuple[str, ...]:
    """The top-level modules exposed to a task, excluding the standalone bootstrap."""
    return tuple(sorted({entry.target.split("/")[1] for entry in selection if entry.target.startswith("packages/")}))


def _recorded_digest(raw: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()


def _read(entry: SelectedEntry) -> bytes:
    _validate_path(entry.relative)
    source = entry.root / entry.relative
    for parent in source.parents:
        if parent.is_symlink():
            raise ValueError(f"worker source {entry.relative} traverses a link")
        if parent == entry.root:
            break
    try:
        info = source.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"installed worker source {entry.relative} is missing") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"installed worker source {entry.relative} is not a regular file")
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError(f"worker source {entry.relative} exceeds the file bound")
    if entry.expected is not None and (_recorded_digest(raw), len(raw)) != entry.expected:
        raise ValueError(f"installed worker source {entry.relative} differs from its RECORD")
    return raw


def copy_runtime_packages(selection: tuple[SelectedEntry, ...], destination: Path) -> None:
    """Populate the reviewed package and bootstrap paths from verified bytes once."""
    if tuple((item.target, item.relative) for item in selection) != tuple(sorted(GUEST_FILES.items())):
        raise ValueError("worker file selection differs from its reviewed inventory")
    for name in ("packages", "worker"):
        (destination / name).mkdir()
    sources: dict[str, bytes] = {}
    for entry in selection:
        _validate_path(entry.target)
        if entry.relative not in sources:
            sources[entry.relative] = _read(entry)
        target = destination / entry.target
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(sources[entry.relative])
