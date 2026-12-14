"""Capture host-selected files without following source links or loading code."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

from vcs_core._file_image import MAX_IMAGE_ENTRIES, MAX_IMAGE_MANIFEST_BYTES, FileImageManifest
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._raw_file_content import MAX_RAW_FILE_BYTES, MAX_RAW_TOTAL_BYTES, RawFilePut
from vcs_core._substrate_driver import KeyedJsonPut, KeyedJsonTreeDraft


@dataclass(frozen=True)
class CapturedFileImage:
    """Immutable capture draft; stored byte correspondence is rechecked before leasing."""

    manifest: FileImageManifest
    blobs: tuple[RawFilePut, ...]

    def __post_init__(self) -> None:
        if type(self.manifest) is not FileImageManifest or type(self.blobs) is not tuple:
            raise ValueError("capture draft requires exact immutable records")
        if any(type(blob) is not RawFilePut for blob in self.blobs):
            raise ValueError("capture draft requires raw immutable bytes")


def capture_file_image(root: Path) -> CapturedFileImage:
    """Capture an explicit root; runtime link materialization must precede this call.

    Descents and file reads use directory descriptors and O_NOFOLLOW. The capture
    identifies observed bytes; concurrent source edits do not change those bytes
    afterward and do not prove a point-in-time snapshot of an external repository.

    The walk is callback-free host I/O over a caller-owned root, so it runs under
    ``trusted_host_file_io`` and callers need not raise the advisory bypass themselves.
    """
    entries: list[dict[str, object]] = []
    blobs: dict[str, RawFilePut] = {}
    total = 0

    def walk(fd: int, relative: str) -> None:
        nonlocal total
        entries.append({"path": relative, "kind": "directory", "mode": 0o755})
        with os.scandir(fd) as listing:
            names: list[str] = []
            for item in listing:
                if len(entries) + len(names) >= MAX_IMAGE_ENTRIES:
                    raise ValueError("image entry count exceeds bounds")
                names.append(item.name)
        names.sort()
        for name in names:
            if len(entries) >= MAX_IMAGE_ENTRIES:
                raise ValueError("image entry count exceeds bounds")
            path = name if relative == "." else relative + "/" + name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise ValueError("image capture refuses links and special files")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if stat.S_ISDIR(info.st_mode):
                flags |= os.O_DIRECTORY
            child = os.open(name, flags, dir_fd=fd)
            try:
                actual = os.fstat(child)
                if (actual.st_dev, actual.st_ino, actual.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
                    raise ValueError("source entry changed during capture")
                if stat.S_ISDIR(actual.st_mode):
                    walk(child, path)
                else:
                    if actual.st_size > MAX_RAW_FILE_BYTES or total + actual.st_size > MAX_RAW_TOTAL_BYTES:
                        raise ValueError("captured image exceeds its byte budget")
                    with os.fdopen(os.dup(child), "rb") as stream:
                        raw = stream.read(MAX_RAW_FILE_BYTES + 1)
                    total += len(raw)
                    if len(raw) > MAX_RAW_FILE_BYTES or total > MAX_RAW_TOTAL_BYTES:
                        raise ValueError("captured image grew beyond its byte budget")
                    sha = hashlib.sha256(raw).hexdigest()
                    entries.append(
                        {
                            "path": path,
                            "kind": "file",
                            "mode": 0o555 if actual.st_mode & 0o111 else 0o444,
                            "size": len(raw),
                            "sha256": sha,
                        }
                    )
                    blobs[sha] = RawFilePut("blobs/" + sha, raw)
            finally:
                os.close(child)

    with trusted_host_file_io():
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            walk(fd, ".")
        finally:
            os.close(fd)
    manifest = FileImageManifest.from_entries(sorted(entries, key=lambda item: str(item["path"])))
    if len(manifest.canonical_bytes) > MAX_IMAGE_MANIFEST_BYTES:
        raise ValueError("component image manifest exceeds its byte bound")
    return CapturedFileImage(manifest, tuple(blobs[key] for key in sorted(blobs)))


def remove_host_tree(root: Path, *, ignore_errors: bool = False) -> None:
    """Remove a caller-owned host tree, such as a capture staging root, without advisory classification.

    The root itself must not be a link; ``shutil.rmtree`` never follows links below it.
    Like capture, removal is callback-free host I/O and runs under ``trusted_host_file_io``.
    """
    with trusted_host_file_io():
        if root.is_symlink():
            raise ValueError("host tree removal refuses a link root")
        if root.exists():
            shutil.rmtree(root, ignore_errors=ignore_errors)


def file_image_content(images: tuple[CapturedFileImage, ...], *, base_head: str | None = None) -> KeyedJsonTreeDraft:
    """Prepare immutable image manifests and ordinary binary blobs for the existing store."""
    if (
        type(images) is not tuple
        or not 1 <= len(images) <= 2
        or any(type(image) is not CapturedFileImage for image in images)
    ):
        raise ValueError("image content requires one or two exact captured drafts")
    puts, blobs = {}, {}
    for image in images:
        if (
            len(image.manifest.entries()) > MAX_IMAGE_ENTRIES
            or len(image.manifest.canonical_bytes) > MAX_IMAGE_MANIFEST_BYTES
        ):
            raise ValueError("component image exceeds its manifest bounds")
        key = image.manifest.ref.digest.removeprefix("sha256:")
        puts[key] = KeyedJsonPut(
            key,
            f"images/{key}/manifest.json",
            {
                "schema": image.manifest.ref.schema,
                "entries": image.manifest.entries(),
            },
        )
        for blob in image.blobs:
            blobs[blob.path] = blob
    return KeyedJsonTreeDraft(
        {"schema": "vcs_core.file_images.v1", "images": [image.manifest.ref.to_json() for image in images]},
        base_head,
        tuple(puts[key] for key in sorted(puts)),
        raw_puts=tuple(blobs[key] for key in sorted(blobs)),
    )
