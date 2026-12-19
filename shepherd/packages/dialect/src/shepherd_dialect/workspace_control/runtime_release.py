"""The pinned upstream interpreter release and its selected, verified host layer.

The prepared runtime's interpreter is an unmodified python-build-standalone release,
pinned here per platform by release tag, archive name and SHA-256. ``install`` verifies
the archive and *selects* its files into a read-only layer under the host cache home:
files are copied byte for byte or left out, never edited, relocated or re-signed.
Registration never fetches; it copies the installed layer, verifying every byte against
the manifest recorded at installation.

    python -m shepherd_dialect.workspace_control.runtime_release install [--archive PATH]

``SHEPHERD_INTERPRETER_ARCHIVE`` names a local archive instead of downloading it.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from vcs_core.file_images import FileImageManifest, capture_file_image, remove_host_tree
from vcs_core.runtime_api import host_cache_home

from shepherd_dialect.workspace_control._worker_target import WORKER_ABIS, WORKER_VERSION

SELECTION_POLICY = "shepherd.interpreter_layer.v1"
ARCHIVE_ENV = "SHEPHERD_INTERPRETER_ARCHIVE"
#: Overrides the layer directory. Test sessions pin it to the real per-user location before they
#: redirect the host cache home, so an installed layer stays visible to isolated sessions.
LAYERS_ENV = "SHEPHERD_INTERPRETER_LAYERS"
INSTALL_HINT = (
    "run `shepherd runtime install` (contributors can run `make native-env`) to install the pinned interpreter layer"
)
_MARKER_SCHEMA = "shepherd.interpreter_layer_marker.v1"
_DOWNLOAD = "https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/{name}"


@dataclass(frozen=True)
class InterpreterRelease:
    """One pinned upstream archive and the platform facts of the interpreter it contains."""

    tag: str
    archive: str
    sha256: str
    os: str
    arch: str
    python_version: str
    abi: str

    @property
    def url(self) -> str:
        return _DOWNLOAD.format(tag=self.tag, name=self.archive.replace("+", "%2B"))


RELEASES: dict[tuple[str, str], InterpreterRelease] = {
    ("darwin", "arm64"): InterpreterRelease(
        tag="20260414",
        archive="cpython-3.12.13+20260414-aarch64-apple-darwin-install_only_stripped.tar.gz",
        sha256="38f71c324ae14ee5ef844c62e06b6faa5ba3040c898b4c1d03b8b6e88794356b",
        os="darwin",
        arch="arm64",
        python_version=WORKER_VERSION,
        abi=WORKER_ABIS["darwin"],
    ),
    ("linux", "aarch64"): InterpreterRelease(
        tag="20260414",
        archive="cpython-3.12.13+20260414-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz",
        sha256="953dcf67ff395d5baff77ef60bc852aaadad4c169e9b8d65dbc40ab9461a13e3",
        os="linux",
        arch="aarch64",
        python_version=WORKER_VERSION,
        abi=WORKER_ABIS["linux"],
    ),
}

# Standard-library subtrees the prepared runtime never loads: build configuration, tests,
# Tcl/Tk (whose notifier the Linux preparation policy denies and whose libraries carry the
# release's only absolute run path), the bundled pip wheels and third-party site-packages.
_EXCLUDED_STDLIB = (
    "site-packages",
    "test",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
)
_STDLIB = "lib/python3.12/"


def current_release() -> InterpreterRelease:
    """The pinned release for this host's platform; unsupported platforms refuse."""
    release = RELEASES.get((sys.platform, platform.machine()))
    if release is None:
        raise RuntimeError(f"no pinned interpreter release for {sys.platform}/{platform.machine()}")
    return release


def select_member(name: str) -> str | None:
    """Map an archive member name to its layer path, or ``None`` when selection leaves it out.

    Only regular files are ever selected; links and special members are refused by the caller.
    """
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] != "python":
        return None
    relative = "/".join(path.parts[1:])
    if relative == "bin/python3.12":
        return relative
    if relative in ("lib/libpython3.12.dylib", "lib/libpython3.12.so.1.0"):
        return relative
    if not relative.startswith(_STDLIB):
        return None
    inner = relative[len(_STDLIB) :]
    top = inner.split("/", 1)[0]
    if (
        top in _EXCLUDED_STDLIB
        or top.startswith("config-3.12")
        or "__pycache__" in PurePosixPath(inner).parts
        or inner.endswith((".pyc", ".pyo"))
        or re.fullmatch(r"lib-dynload/_tkinter\..*", inner)
    ):
        return None
    return relative


def default_layer_root() -> Path:
    """Where the layer directory resolves now, without creating anything."""
    override = os.environ.get(LAYERS_ENV)
    if override:
        if not Path(override).is_absolute():
            raise ValueError(f"{LAYERS_ENV} must be an absolute path")
        return Path(override)
    return host_cache_home() / "shepherd" / "interpreter-layers"


def layer_root() -> Path:
    """The per-user interpreter-layer directory, created owner-only on first use."""
    root = default_layer_root()
    owned = (root,) if os.environ.get(LAYERS_ENV) else (root.parent, root)
    # Only the directories this module owns must be owner-only; create them with that mode
    # rather than letting ``parents=True`` create them with the default mode.
    owned[0].parent.mkdir(parents=True, exist_ok=True)
    for path in owned:
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError(
                f"interpreter layer directory {path} has unsafe ownership or mode; it must be owned by you with"
                f" mode 0700 (chmod 700 {path}), or set {LAYERS_ENV} to an owner-only directory"
            )
    return root.resolve(strict=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _obtain_archive(release: InterpreterRelease, archive: Path | None, root: Path) -> Path:
    """Return a local archive whose SHA-256 equals the pin; download it only when none is given."""
    if archive is None and os.environ.get(ARCHIVE_ENV):
        archive = Path(os.environ[ARCHIVE_ENV])
    if archive is None:
        downloads = root / "archives"
        downloads.mkdir(mode=0o700, exist_ok=True)
        archive = downloads / release.archive
        if not archive.is_file() or _sha256(archive) != release.sha256:
            partial = archive.with_name(archive.name + "." + uuid.uuid4().hex + ".part")
            try:
                with urllib.request.urlopen(release.url, timeout=300) as response, partial.open("wb") as stream:  # noqa: S310 - pinned https release
                    shutil.copyfileobj(response, stream)
                partial.replace(archive)
            finally:
                partial.unlink(missing_ok=True)
    actual = _sha256(archive)
    if actual != release.sha256:
        raise ValueError(f"interpreter archive {archive} has SHA-256 {actual}, not the pinned {release.sha256}")
    return archive


def _extract_selected(archive: Path, destination: Path) -> int:
    """Write every selected regular member byte for byte; return how many were selected."""
    selected = 0
    with tarfile.open(archive, "r:*") as bundle:
        for member in bundle:
            target = select_member(member.name)
            if target is None:
                continue
            if not member.isreg():
                raise ValueError(f"interpreter archive member {member.name} is not a regular file")
            path = destination / target
            path.parent.mkdir(parents=True, exist_ok=True)
            source = bundle.extractfile(member)
            assert source is not None
            with source, path.open("xb") as stream:
                shutil.copyfileobj(source, stream)
            path.chmod(0o555 if member.mode & 0o111 else 0o444)
            selected += 1
    if not (destination / "bin/python3.12").is_file():
        raise ValueError("interpreter archive does not contain the selected interpreter")
    return selected


def _freeze(root: Path) -> None:
    for directory, _subdirectories, _files in os.walk(root, topdown=False):
        Path(directory).chmod(0o555)


def _marker_path(release: InterpreterRelease, root: Path) -> Path:
    return root / (release.sha256 + ".json")


def _read_marker(release: InterpreterRelease, root: Path) -> FileImageManifest | None:
    path = _marker_path(release, root)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            return None
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    expected = {"schema", "policy", "release", "archive", "archive_sha256", "manifest"}
    if type(value) is not dict or set(value) != expected:
        return None
    if (value["schema"], value["policy"], value["release"], value["archive"], value["archive_sha256"]) != (
        _MARKER_SCHEMA,
        SELECTION_POLICY,
        release.tag,
        release.archive,
        release.sha256,
    ):
        return None
    try:
        return FileImageManifest(value["manifest"].encode())
    except (AttributeError, ValueError):
        return None


def _layer_matches(tree: Path, manifest: FileImageManifest) -> bool:
    """Check all selected bytes, paths and frozen modes before reusing an installation."""
    try:
        if capture_file_image(tree).manifest != manifest:
            return False
        return all(
            stat.S_IMODE((tree if entry["path"] == "." else tree / entry["path"]).lstat().st_mode)
            == (0o555 if entry["kind"] == "directory" else entry["mode"])
            for entry in manifest.entries()
        )
    except (OSError, ValueError):
        return False


def install_interpreter_layer(archive: Path | None = None) -> Path:
    """Install or repair the pinned layer under its installation lock."""
    release = current_release()
    root = layer_root()
    tree = root / release.sha256
    lock = os.open(root / (release.sha256 + ".lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        installed = _read_marker(release, root)
        if installed is not None and tree.is_dir() and not tree.is_symlink() and _layer_matches(tree, installed):
            if archive is not None:
                # An explicit --archive is an assertion even on a warm installation.
                _obtain_archive(release, archive, root)
            return tree
        source = _obtain_archive(release, archive, root)
        staging = Path(tempfile.mkdtemp(prefix=release.sha256 + ".build.", dir=root))
        try:
            _extract_selected(source, staging)
            manifest = capture_file_image(staging).manifest
            # Readers do not take this lock. They verify each copied file against the
            # marker; publish no marker while replacing the tree, so they either
            # consume verified bytes or refuse a missing/changed entry.
            _marker_path(release, root).unlink(missing_ok=True)
            if tree.exists() or tree.is_symlink():
                _remove_frozen(tree)
            staging.replace(tree)
        finally:
            if staging.exists():
                _remove_frozen(staging)
        # Freeze after the rename (macOS renames only owner-writable directories). An interrupted
        # freeze leaves no marker, so the next install removes and rebuilds the tree.
        _freeze(tree)
        marker = _marker_path(release, root)
        temporary = marker.with_name(marker.name + "." + uuid.uuid4().hex)
        try:
            temporary.write_text(
                json.dumps(
                    {
                        "schema": _MARKER_SCHEMA,
                        "policy": SELECTION_POLICY,
                        "release": release.tag,
                        "archive": release.archive,
                        "archive_sha256": release.sha256,
                        "manifest": manifest.canonical_bytes.decode(),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            temporary.chmod(0o600)
            temporary.replace(marker)
        finally:
            temporary.unlink(missing_ok=True)
        return tree
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)


def _remove_frozen(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        for directory, _subdirectories, _files in os.walk(path):
            Path(directory).chmod(0o700)
        remove_host_tree(path)
    else:
        path.unlink(missing_ok=True)


def installed_interpreter_layer() -> tuple[Path, FileImageManifest]:
    """Return the installed layer tree and its recorded manifest, or refuse naming the install command."""
    release = current_release()
    if not default_layer_root().exists():
        raise RuntimeError(f"the pinned interpreter layer {release.archive} is not installed; {INSTALL_HINT}")
    root = layer_root()
    tree = root / release.sha256
    manifest = _read_marker(release, root)
    if manifest is None or tree.is_symlink() or not tree.is_dir():
        raise RuntimeError(f"the pinned interpreter layer {release.archive} is not installed; {INSTALL_HINT}")
    return tree, manifest


def verify_interpreter_layer() -> Path:
    """Verify the full installed inventory and frozen modes without fetching or repairing."""
    tree, manifest = installed_interpreter_layer()
    if not _layer_matches(tree, manifest):
        raise ValueError(f"the installed interpreter layer differs from its verified manifest. {INSTALL_HINT}")
    return tree


def copy_interpreter_layer(destination: Path) -> None:
    """Copy the installed layer into a fresh ``destination``, checking each file against its manifest.

    A file whose size or SHA-256 differs from installation refuses; nothing is repaired here.
    """
    tree, manifest = installed_interpreter_layer()
    destination.mkdir(parents=True)
    for entry in manifest.entries():
        relative = entry["path"]
        if relative == ".":
            continue
        target = destination / relative
        if entry["kind"] == "directory":
            target.mkdir()
            continue
        source = tree / relative
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(entry["size"] + 1)
        if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError(f"interpreter layer file {relative} changed after installation; {INSTALL_HINT}")
        with target.open("xb") as stream:
            stream.write(raw)
        target.chmod(entry["mode"])


def main(argv: list[str] | None = None) -> int:
    """``install``: verify, select and record the pinned layer; ``path``: print the installed tree."""
    parser = argparse.ArgumentParser(prog="python -m shepherd_dialect.workspace_control.runtime_release")
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", help="install the pinned interpreter layer for this platform")
    install.add_argument("--archive", type=Path, help="a local copy of the pinned archive")
    commands.add_parser("path", help="print the installed layer tree")
    options = parser.parse_args(argv)
    if options.command == "install":
        tree = install_interpreter_layer(options.archive)
        print(f"Interpreter layer {current_release().archive}: {tree}")  # noqa: T201
        return 0
    tree, _manifest = installed_interpreter_layer()
    print(tree)  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
