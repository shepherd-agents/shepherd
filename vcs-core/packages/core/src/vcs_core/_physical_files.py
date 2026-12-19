"""Descriptor-relative observations of managed regular files.

Git tracks only executability. The checkout additionally owns the spelling,
permission bits and identity of a regular, single-link file on this volume.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from vcs_core._regular_file import alias_key
from vcs_core.types import posix_to_git_mode

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

PERMISSIONS = frozenset({0o600, 0o644, 0o700, 0o755})
DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
TEMPORARY = ".vcscore-materializing-"
ExactPhysicalKind = Literal["absent", "file", "symlink", "directory", "unsupported"]


@dataclass(frozen=True)
class ExactPhysicalState:
    """Physical observation independent of the Git index and ignore rules."""

    path: str
    kind: ExactPhysicalKind
    content: bytes | None = None
    mode: int | None = None
    permissions: int | None = None
    identity: tuple[int, ...] | None = None
    detail: str | None = None

    @property
    def file_tuple(self) -> tuple[bytes, int] | None:
        if self.kind != "file" or self.content is None or self.mode is None:
            return None
        return (self.content, self.mode)

    @property
    def is_unsupported(self) -> bool:
        return self.kind not in {"absent", "file"}


def check_permissions(path: str, permissions: int) -> int:
    if permissions not in PERMISSIONS:
        raise ValueError(
            f"unsupported permissions {permissions:04o} on {path!r}. "
            "Choose 0600 or 0644 for data, 0700 or 0755 for executables before retrying."
        )
    return permissions


def creation_mask() -> int:
    """Read the inherited policy without ever changing the process-wide umask."""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", "import os; print(os.umask(0))"],
        check=True,
        capture_output=True,
    )
    return int(result.stdout)


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _entry(parent: int, part: str) -> os.stat_result | None:
    try:
        info = os.stat(part, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    entries = os.listdir(parent)
    if part not in entries:
        matched = next((name for name in entries if alias_key(name) == alias_key(part)), None)
        raise ValueError(
            f"ambiguous physical spelling {part!r} aliases {matched!r}. "
            "Preserve the occupant and use a distinct, unambiguous name."
        )
    return info


def _check_lengths(parent: int, parts: list[str]) -> None:
    bound = os.fpathconf(parent, "PC_NAME_MAX")
    for part in [*parts, TEMPORARY + "0" * 32]:
        if bound > 0 and len(os.fsencode(part)) > bound:
            raise ValueError(f"component {part!r} exceeds the {bound}-byte filesystem name limit")


@contextmanager
def parent_directory(root: Path, path: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    """Open a canonical parent, checking every component before following it."""
    *ancestors, leaf = path.split("/")
    if any(
        part in {"", ".", ".."}
        or alias_key(part) in {".git", ".vcscore"}
        or alias_key(part).startswith(".vcs-core-restore-")
        for part in (*ancestors, leaf)
    ):
        raise ValueError(f"unsafe physical path {path!r}")
    parent = os.open(root, DIRECTORY)
    try:
        for index, part in enumerate(ancestors):
            info = _entry(parent, part)
            if info is None:
                _check_lengths(parent, [*ancestors[index:], leaf])
                if not create:
                    raise FileNotFoundError(part)
                os.mkdir(part, dir_fd=parent)
                os.fsync(parent)
                info = _entry(parent, part)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"unsupported physical ancestor {part!r}")
            child = os.open(part, DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
            if not os.path.samestat(info, os.fstat(parent)):
                raise ValueError(f"physical ancestor {part!r} changed during lookup")
        _check_lengths(parent, [leaf])
        yield parent, leaf
    finally:
        os.close(parent)


def observe_leaf(parent: int, leaf: str, path: str, maximum: int | None = None) -> ExactPhysicalState:
    info = _entry(parent, leaf)
    if info is None:
        return ExactPhysicalState(path, "absent")
    if stat.S_ISLNK(info.st_mode):
        return ExactPhysicalState(path, "symlink", detail="symbolic link")
    if stat.S_ISDIR(info.st_mode):
        return ExactPhysicalState(path, "directory")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"links and non-regular files are unsupported at {path!r}")
    permissions = check_permissions(path, stat.S_IMODE(info.st_mode))
    if maximum is not None and info.st_size > maximum:
        raise ValueError(f"file exceeds {maximum} bytes")
    expected = file_identity(info)
    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        if file_identity(os.fstat(fd)) != expected:
            raise ValueError(f"file {path!r} changed before read")
        data = source.read(info.st_size + 1)
        if (
            len(data) != info.st_size
            or file_identity(os.fstat(fd)) != expected
            or file_identity(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) != expected
        ):
            raise ValueError(f"file {path!r} changed during read")
    return ExactPhysicalState(path, "file", data, posix_to_git_mode(info.st_mode), permissions, expected)


def observe(root: Path, path: str, *, maximum: int | None = None) -> ExactPhysicalState:
    try:
        with parent_directory(root, path) as (parent, leaf):
            try:
                return observe_leaf(parent, leaf, path, maximum)
            except FileNotFoundError as exc:
                raise ValueError(f"file {path!r} changed during read") from exc
    except FileNotFoundError:
        return ExactPhysicalState(path, "absent")
    except (ValueError, OSError) as exc:
        return ExactPhysicalState(path, "unsupported", detail=str(exc))


def validate_names(root: Path, paths: Iterable[str]) -> None:
    """Check possible future aliases even if neither name exists on disk yet."""
    by_parent: dict[tuple[str, str], str] = {}
    for path in paths:
        parent = ""
        for part in path.split("/"):
            key = parent, alias_key(part)
            other = by_parent.setdefault(key, part)
            if other != part and not _distinct(root, parent, other, part):
                raise ValueError(
                    f"ambiguous checkout names {parent + other!r} and {parent + part!r}. "
                    "Choose distinct physical names before checkout."
                )
            parent += part + "/"


def _distinct(root: Path, prefix: str, left: str, right: str) -> bool:
    """Use real directory lookups and, for missing names, the destination volume."""
    try:
        with parent_directory(root, prefix + left) as (parent, _):
            first = _entry(parent, left)
            second = _entry(parent, right)
            if first is not None or second is not None:
                return first is None or second is None or not os.path.samestat(first, second)
            return _case_sensitive(parent, left, right)
    except FileNotFoundError:
        return _case_sensitive(root, left, right)


def _case_sensitive(parent: int | Path, left: str, right: str) -> bool:
    if sys.platform == "darwin":
        # Darwin sys/unistd.h defines _PC_CASE_SENSITIVE, absent from Python's name table.
        sensitive = os.fpathconf(parent, 11) if isinstance(parent, int) else os.pathconf(parent, 11)
        return sensitive == 1 and unicodedata.normalize("NFC", left) != unicodedata.normalize("NFC", right)
    # Positive evidence from an existing name is needed on Linux mounts which
    # can independently opt into case folding at a directory boundary.
    for entry in os.listdir(parent):  # noqa: PTH208 - dir_fd input
        alternate = entry.swapcase()
        if alternate == entry:
            continue
        try:
            if isinstance(parent, int):
                os.stat(alternate, dir_fd=parent, follow_symlinks=False)
            else:
                (parent / alternate).lstat()
        except FileNotFoundError:
            return True
    return False
