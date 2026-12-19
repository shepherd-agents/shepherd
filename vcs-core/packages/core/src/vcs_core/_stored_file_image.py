"""Verified raw image retrieval and immutable retention in existing substrate stores."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING

import pygit2

from vcs_core._file_image import MAX_IMAGE_ENTRIES, MAX_IMAGE_MANIFEST_BYTES, FileImageManifest
from vcs_core._patch_manager import trusted_host_file_io

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from typing import Any

    from vcs_core._image_request import StoredFileImage
    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._world_storage_manager import WorldStorageManager


def image_store(manager: WorldStorageManager, image: StoredFileImage) -> SubstrateStore:
    store = manager.store(image.store_id)
    if store.identity.resource_id != image.resource_id:
        raise ValueError("image store/resource identity mismatch")
    return store


def read_manifest(manager: WorldStorageManager, image: StoredFileImage) -> FileImageManifest:
    store = image_store(manager, image)
    if store.read_revision_metadata(image.head).byte_authority != "structured-tree":
        raise ValueError("stored images require a structured revision")
    raw = _bounded_blob(store, image.head, image.manifest_path, MAX_IMAGE_MANIFEST_BYTES)
    if raw is None or len(raw) > MAX_IMAGE_MANIFEST_BYTES:
        raise ValueError("image manifest is missing or oversized")
    manifest = FileImageManifest(raw)
    if len(manifest.entries()) > MAX_IMAGE_ENTRIES or manifest.ref != image.ref:
        raise ValueError("stored image manifest does not match its reference/bounds")
    return manifest


def read_image_entries(
    manager: WorldStorageManager, image: StoredFileImage, manifest: FileImageManifest
) -> Iterator[tuple[dict[str, Any], bytes | None]]:
    """Read one exact image, retaining only its blob tree for this traversal.

    Every file occurrence still loads and checks its bytes. This byte-consuming
    read never consults or records a verdict; no tree or blob is retained by the
    store or reused by a later call. Verify-only callers use verify_image_entries.
    Directory-only images need no blob tree. Preserve manifest order so partial
    materialization retains the same cleanup semantics.
    """
    store = image_store(manager, image)
    if manifest.ref != image.ref:
        raise ValueError("image manifest does not match its reference")
    repo = store.repo
    blobs: pygit2.Tree | None = None
    for entry in manifest.entries():
        if entry["kind"] == "directory":
            yield entry, None
            continue
        if blobs is None:
            commit = repo[pygit2.Oid(hex=image.head)]
            if not isinstance(commit, pygit2.Commit):
                raise TypeError("image retrieval coordinate is not a commit")
            try:
                parent = commit.tree["data/blobs"]
            except KeyError as exc:
                raise ValueError("stored image blob tree is absent") from exc
            if parent.filemode != pygit2.GIT_FILEMODE_TREE:
                raise ValueError("stored image blob parent must be a tree")
            parent_tree = repo[parent.id]
            if not isinstance(parent_tree, pygit2.Tree):
                raise ValueError("stored image blob parent must be a tree")
            blobs = parent_tree
        raw = _tree_blob(repo, blobs, entry["sha256"], entry["size"])
        if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError("stored image file is missing or corrupt")
        yield entry, raw
        # Release this buffer before loading the next file occurrence.
        del raw


def verify_image_entries(manager: WorldStorageManager, image: StoredFileImage, manifest: FileImageManifest) -> None:
    """Verify every entry of one exact image, or reuse this store's completed verdict.

    The verdict key is the exact commit, manifest path and manifest digest; the caller
    has already re-read and matched that manifest. Only a complete traversal records a
    verdict, so a refused read always recurs. Materialization must not use this helper.
    """
    from vcs_core._content_verdicts import IMAGE_ENTRIES, VERIFIED_RAW_BLOBS, verdicts_for

    store = image_store(manager, image)
    verdicts = verdicts_for(store)
    if manifest.ref != image.ref:
        raise ValueError("image manifest does not match its reference")
    verdict = (IMAGE_ENTRIES, image.head, image.manifest_path, manifest.ref.digest)
    if verdicts.contains(verdict):
        return
    commit = store.repo[pygit2.Oid(hex=image.head)]
    if not isinstance(commit, pygit2.Commit):
        raise TypeError("image retrieval coordinate is not a commit")
    verified = verdicts.get((VERIFIED_RAW_BLOBS, str(commit.tree_id)))
    if isinstance(verified, frozenset) and all(
        (entry["sha256"], entry["size"]) in verified for entry in manifest.entries() if entry["kind"] != "directory"
    ):
        # Plan-entry validation of this exact tree already checked mode, size and SHA-256
        # of every data/blobs/<sha256> this manifest cites.
        verdicts.record(verdict)
        return
    for _entry, raw in read_image_entries(manager, image, manifest):
        del raw
    verdicts.record(verdict)


def pin_image(manager: WorldStorageManager, image: StoredFileImage, transient: str) -> None:
    """Install immutable refs; never overwrite another claimant or move selected state."""
    repo = image_store(manager, image).repo
    for ref in ("refs/vcscore/artifact-images/" + image.head, transient):
        with repo.transaction() as transaction:
            transaction.lock_ref(ref)
            current = repo.references.get(ref)
            if current is not None and str(current.target) != image.head:
                raise ValueError("image retention ref is already bound to different content")
            transaction.set_target(ref, pygit2.Oid(hex=image.head))


def unpin_image(manager: WorldStorageManager, image: StoredFileImage, transient: str) -> None:
    repo = image_store(manager, image).repo
    with repo.transaction() as transaction:
        transaction.lock_ref(transient)
        current = repo.references.get(transient)
        if current is not None:
            if str(current.target) != image.head:
                raise ValueError("refusing to remove another image's retention pin")
            transaction.remove(transient)


def materialize_image(
    manager: WorldStorageManager,
    image: StoredFileImage,
    manifest: FileImageManifest,
    root: Path,
) -> None:
    with trusted_host_file_io():
        for entry, raw in read_image_entries(manager, image, manifest):
            if entry["path"] == ".":
                continue
            path = root / entry["path"]
            if entry["kind"] == "directory":
                path.mkdir(mode=0o755)
                path.chmod(0o755)
            else:
                assert raw is not None
                with path.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fchmod(stream.fileno(), entry["mode"])
                    os.fsync(stream.fileno())


def _bounded_blob(store: SubstrateStore, head: str, path: str, maximum: int) -> bytes:
    commit = store.repo[pygit2.Oid(hex=head)]
    if not isinstance(commit, pygit2.Commit):
        raise TypeError("image retrieval coordinate is not a commit")
    return _tree_blob(store.repo, commit.tree, path, maximum)


def _tree_blob(repo: pygit2.Repository, tree: pygit2.Tree, path: str, maximum: int) -> bytes:
    try:
        entry = tree[path]
    except KeyError as exc:
        raise ValueError("stored image entry is absent") from exc
    if entry.filemode != pygit2.GIT_FILEMODE_BLOB:
        raise ValueError("stored image bytes must be regular Git blobs")
    blob = repo[entry.id]
    if not isinstance(blob, pygit2.Blob) or blob.size > maximum:
        raise ValueError("stored image blob exceeds its byte bound")
    return bytes(blob.data)
