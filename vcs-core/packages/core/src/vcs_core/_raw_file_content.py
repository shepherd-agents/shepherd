"""Bounded raw files in an existing structured substrate revision."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vcs_core._errors import InvalidRepositoryStateError

if TYPE_CHECKING:
    import pygit2

MAX_RAW_FILE_BYTES = 256 * 1024 * 1024
MAX_RAW_TOTAL_BYTES = 1024 * 1024 * 1024
MAX_RAW_FILES = 20_000


def file_path(value: str) -> None:
    if type(value) is not str or not value or len(value.encode("utf-8")) > 4096:
        raise ValueError("raw file path must be a bounded string")
    if "\\" in value or any(ord(char) < 32 for char in value):
        raise ValueError("raw file path contains forbidden characters")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("raw file path must have normalized relative components")


@dataclass(frozen=True)
class RawFilePut:
    """Exact bytes, never a path to mutable caller content or arbitrary serializer."""

    path: str
    data: bytes

    def __post_init__(self) -> None:
        file_path(self.path)
        if type(self.data) is not bytes or len(self.data) > MAX_RAW_FILE_BYTES:
            raise ValueError("raw file exceeds its exact byte bound")

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.data).hexdigest()


def validate_raw_files(raw: tuple[RawFilePut, ...], json_paths: tuple[str, ...], deletes: tuple[str, ...]) -> None:
    if type(raw) is not tuple or len(raw) > MAX_RAW_FILES or any(type(item) is not RawFilePut for item in raw):
        raise ValueError("raw files require a bounded tuple of exact records")
    if sum(len(item.data) for item in raw) > MAX_RAW_TOTAL_BYTES:
        raise ValueError("raw files exceed the revision byte budget")
    paths = (*json_paths, *(item.path for item in raw))
    if len(set(paths)) != len(paths) or set(paths).intersection(deletes):
        raise ValueError("raw/JSON revision entries collide")
    seen = set(paths)
    for path in paths:
        parts = path.split("/")
        if any("/".join(parts[:index]) in seen for index in range(1, len(parts))):
            raise ValueError("revision file/directory paths collide")


def raw_plan_digest(repo: pygit2.Repository, tree: pygit2.Tree, entry: dict[str, Any]) -> str:
    """Check raw entry fields, mode and size before allocating its Git blob bytes."""
    import pygit2

    size = entry.get("size")
    if set(entry) != {"path", "payload_digest", "encoding", "size"} or type(size) is not int:
        raise InvalidRepositoryStateError("raw plan entry has invalid fields")
    if not 0 <= size <= MAX_RAW_FILE_BYTES:
        raise InvalidRepositoryStateError("raw plan entry exceeds its file budget")
    try:
        stored = tree[entry["path"]]
    except KeyError as exc:
        raise InvalidRepositoryStateError("raw plan entry is absent") from exc
    blob = repo[stored.id]
    if stored.filemode != pygit2.GIT_FILEMODE_BLOB or not isinstance(blob, pygit2.Blob) or blob.size != size:
        raise InvalidRepositoryStateError("raw plan entry mode/size disagrees with stored bytes")
    return "sha256:" + hashlib.sha256(blob.data).hexdigest()
