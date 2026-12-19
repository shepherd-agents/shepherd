"""One bounded, link-free regular-file operation, shared by host and confined child.

Run this fixed standard-library module in isolated mode for an explicitly jailed
replacement. File contents travel only through standard input. Use descriptor-
relative lookups throughout so a substituted parent cannot redirect the write.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import unicodedata
import uuid
from contextlib import ExitStack, contextmanager, suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_PROTECTED = {".git", ".vcscore", ".jj", ".shepherd", ".shepherd-inputs", ".claude-scratch", ".claude-sdk-scratch"}
_MAX_PATH = 4096
_MAX_NAME = 255


def validate_path(path: str) -> None:
    """Reject controls and ambiguous spelling before any OS path normalization."""
    if (
        type(path) is not str
        or not path
        or len(path.encode()) > _MAX_PATH
        or "\\" in path
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
    ):
        raise ValueError("expected a bounded canonical relative file path")
    for part in path.split("/"):
        if part in ("", ".", "..") or len(part.encode()) > _MAX_NAME or part.endswith((" ", ".")):
            raise ValueError("expected a canonical relative file path without aliases")
        if alias_key(part) in _PROTECTED or alias_key(part).startswith(".vcs-core-restore-"):
            raise ValueError(f"protected metadata path {path!r}")


def alias_key(part: str) -> str:
    """Use the same conservative case and Unicode rule on all carriers."""
    return unicodedata.normalize("NFC", part).casefold()


def reject_alias(part: str, entries: Iterator[str]) -> None:
    """An alternate spelling is neither a new name nor an exact match."""
    key = alias_key(part)
    aliases = [name for name in entries if alias_key(name) == key]
    if aliases and part not in aliases:
        raise ValueError(f"ambiguous file name {part!r} aliases {aliases[0]!r}")


@contextmanager
def _parent(root: Path | str, path: str) -> Iterator[tuple[int, str]]:
    validate_path(path)
    *parents, leaf = path.split("/")
    with ExitStack() as stack:
        parent = os.open(root, _DIRECTORY)
        stack.callback(os.close, parent)
        for part in parents:
            reject_alias(part, iter(os.listdir(parent)))  # noqa: PTH208 - anchored directory descriptor
            parent = os.open(part, _DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        reject_alias(leaf, iter(os.listdir(parent)))  # noqa: PTH208 - anchored directory descriptor
        yield parent, leaf


def _identity(info: os.stat_result) -> tuple[int, ...]:
    if stat.S_ISDIR(info.st_mode):
        raise IsADirectoryError("expected a regular file, found a directory")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("links and non-regular files are unsupported")
    if info.st_mode & 0o111:
        raise ValueError("expected a non-executable regular file")
    if stat.S_IMODE(info.st_mode) not in {0o600, 0o644}:
        raise ValueError(f"unsupported regular file permissions {stat.S_IMODE(info.st_mode):04o}")
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(parent: int, leaf: str, maximum: int) -> bytes | None:
    try:
        info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    expected = _identity(info)
    if info.st_size > maximum:
        raise ValueError(f"file exceeds {maximum} bytes")
    fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        if _identity(os.fstat(fd)) != expected:
            raise ValueError("file changed before read")
        data = source.read(maximum + 1)
        if (
            len(data) != info.st_size
            or _identity(os.fstat(fd)) != expected
            or _identity(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) != expected
        ):
            raise ValueError("file changed during read")
    return data


def read_regular(root: Path | str, path: str, maximum: int) -> bytes | None:
    """Read exactly one bounded regular file through an existing directory."""
    with _parent(root, path) as (parent, leaf):
        return _read(parent, leaf, maximum)


def digest(data: bytes | None) -> str:
    """Distinguish absence from an empty file."""
    return "absent" if data is None else "sha256:" + hashlib.sha256(data).hexdigest()


def replace_regular(root: Path | str, path: str, maximum: int, previous: str, expected: str, data: bytes) -> None:
    """Compare, atomically replace within one directory, and read back exact bytes."""
    if len(data) > maximum or digest(data) != expected:
        raise ValueError("file bytes disagree with the admitted content")
    with _parent(root, path) as (parent, leaf):
        if digest(_read(parent, leaf, maximum)) != previous:
            raise ValueError("file differs from the selected input")
        if previous == expected:
            return
        original = None if previous == "absent" else os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        temporary = ".vcscore-write-" + uuid.uuid4().hex
        mode = 0o644 if original is None else stat.S_IMODE(original.st_mode)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                if original is not None:
                    os.fchmod(fd, mode)
            if digest(_read(parent, leaf, maximum)) != previous or _read(parent, temporary, maximum) != data:
                raise ValueError("candidate changed before atomic replacement")
            if original is not None and _identity(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) != _identity(
                original
            ):
                raise ValueError("candidate changed before atomic replacement")
            os.replace(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)
        if _read(parent, leaf, maximum) != data:
            raise ValueError("candidate differs from proposed content")


if __name__ == "__main__":
    _, relative, limit, before, after = sys.argv
    replace_regular(".", relative, int(limit), before, after, sys.stdin.buffer.read(int(limit) + 1))
