"""Pure, immutable filesystem manifests for captured execution images."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from vcs_core._preparation_records import canonical, require_digest
from vcs_core._raw_file_content import MAX_RAW_FILE_BYTES, MAX_RAW_TOTAL_BYTES, file_path

FILE_IMAGE_SCHEMA = "vcs_core.file_image.v1"
MAX_IMAGE_ENTRIES = 10_000
MAX_IMAGE_MANIFEST_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class FileImageRef:
    digest: str
    schema: str = FILE_IMAGE_SCHEMA

    def __post_init__(self) -> None:
        require_digest(self.digest)
        if type(self.schema) is not str or self.schema != FILE_IMAGE_SCHEMA:
            raise ValueError("unsupported file image schema")

    def to_json(self) -> dict[str, str]:
        return {"schema": self.schema, "digest": self.digest}


@dataclass(frozen=True)
class FileImageManifest:
    """Canonical bytes validated identically at construction and stored readback."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        raw = self.canonical_bytes
        if type(raw) is not bytes or len(raw) > MAX_IMAGE_MANIFEST_BYTES * 2:
            raise ValueError("image manifest exceeds its byte bound")
        try:
            value = json.loads(raw.decode("utf-8"))
            _validate(value)
            if canonical(value) != raw:
                raise ValueError("image manifest is not canonical")
        except (UnicodeError, RecursionError, OverflowError) as exc:
            raise ValueError("invalid image manifest encoding") from exc

    @classmethod
    def from_entries(cls, entries: list[dict[str, Any]]) -> FileImageManifest:
        return cls.from_json({"schema": FILE_IMAGE_SCHEMA, "entries": entries})

    @classmethod
    def from_json(cls, value: object) -> FileImageManifest:
        """Admit a decoded manifest using this record's canonical byte contract."""
        _validate(value)
        return cls(canonical(value))

    @property
    def ref(self) -> FileImageRef:
        return FileImageRef("sha256:" + hashlib.sha256(self.canonical_bytes).hexdigest())

    def entries(self) -> list[dict[str, Any]]:
        return json.loads(self.canonical_bytes)["entries"]  # type: ignore[no-any-return]

    @property
    def total_bytes(self) -> int:
        return sum(entry.get("size", 0) for entry in self.entries())


def _validate(value: Any) -> None:
    if (
        type(value) is not dict
        or set(value) != {"schema", "entries"}
        or type(value["schema"]) is not str
        or value["schema"] != FILE_IMAGE_SCHEMA
    ):
        raise ValueError("unsupported image manifest")
    entries = value["entries"]
    if type(entries) is not list or not 1 <= len(entries) <= MAX_IMAGE_ENTRIES * 2:
        raise ValueError("image entry count exceeds bounds")
    paths: dict[str, str] = {}
    aliases: set[str] = set()
    total = 0
    for entry in entries:
        if type(entry) is not dict or type(entry.get("kind")) is not str:
            raise ValueError("invalid image entry")
        kind = entry["kind"]
        expected = {"path", "kind", "mode"} | ({"size", "sha256"} if kind == "file" else set())
        if kind not in ("file", "directory") or set(entry) != expected:
            raise ValueError("image entries must be exact regular file/directory records")
        path = entry["path"]
        if type(path) is not str:
            raise ValueError("image path must be an exact string")
        if path != ".":
            file_path(path)
        if type(path) is not str or path in paths:
            raise ValueError("duplicate image path")
        # Conservative portability rule covers APFS case/normalization equivalence.
        alias = unicodedata.normalize("NFD", path).casefold()
        if alias in aliases:
            raise ValueError("image paths collide on the target filesystem")
        if type(entry["mode"]) is not int or entry["mode"] not in ((0o755,) if kind == "directory" else (0o444, 0o555)):
            raise ValueError("image mode is outside the normalized profile")
        if path != "." and paths.get(path.rpartition("/")[0] or ".") != "directory":
            raise ValueError("image path has no declared directory parent")
        if path == "." and kind != "directory":
            raise ValueError("image root must be a directory")
        if kind == "file":
            size, sha = entry["size"], entry["sha256"]
            if type(size) is not int or not 0 <= size <= MAX_RAW_FILE_BYTES:
                raise ValueError("image file exceeds its byte bound")
            if type(sha) is not str or re.fullmatch("[0-9a-f]{64}", sha) is None:
                raise ValueError("image file requires an exact SHA-256")
            total += size
        paths[path] = kind
        aliases.add(alias)
    if "." not in paths or list(paths) != sorted(paths) or total > MAX_RAW_TOTAL_BYTES:
        raise ValueError("image ordering/root/total byte bound is invalid")


def combine_file_images(runtime: FileImageManifest, task: FileImageManifest) -> FileImageManifest:
    """Share only the identical root; reject every other overlapping namespace entry."""
    if type(runtime) is not FileImageManifest or type(task) is not FileImageManifest:
        raise ValueError("image composition requires exact immutable manifests")
    left, right = runtime.entries(), task.entries()
    if left[0] != right[0]:
        raise ValueError("component image roots disagree")
    if runtime.total_bytes + task.total_bytes > MAX_RAW_TOTAL_BYTES:
        raise ValueError("combined image exceeds its byte budget")
    # Component capture/readback enforce 10,000 entries; combined images allow 20,000.
    return FileImageManifest.from_entries(sorted(left + right[1:], key=lambda item: item["path"]))
