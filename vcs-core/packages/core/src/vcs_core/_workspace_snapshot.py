"""Render store workspace trees as filesystem snapshots for session overlays."""

from __future__ import annotations

import json
import shutil
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._posix_primitives import contains_mount, rename_exclusive
from vcs_core._pygit2_helpers import require_blob, require_commit, require_tree, sorted_tree_entries
from vcs_core._snapshot_cache import SnapshotPin, pin_snapshot, record_snapshot
from vcs_core._workspace_paths import normalize_workspace_relative_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._world_types import WorldCommit
    from vcs_core.store import Store


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """A rendered immutable-ish workspace tree plus sidecar metadata."""

    root: Path
    metadata_path: Path
    tree_oid: str
    file_count: int
    pin: SnapshotPin | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class SelectedWorkspaceTree:
    """Exact selected input, resolved through its world binding and validated store."""

    repo: pygit2.Repository
    world_oid: str
    binding: str
    store_id: str
    resource_id: str
    head: str
    tree_oid: str
    read_world: Callable[[str], WorldCommit] | None = field(default=None, repr=False, compare=False)


def workspace_tree_metadata(
    substrate: SubstrateStore, *, store_id: str, resource_id: str, head: str
) -> tuple[str | None, dict[str, object]]:
    """Validate identity, commit, manifest digest and byte authority before any file read."""
    try:
        if (
            substrate.identity.store_id != store_id
            or substrate.identity.resource_id != resource_id
            or substrate.identity.kind != "filesystem"
        ):
            raise InvalidRepositoryStateError("Selected workspace binding disagrees with its substrate store identity.")
        metadata = substrate.read_revision_metadata(head)
        commit = require_commit(substrate.repo, pygit2.Oid(hex=head), context="selected workspace revision")
        payload = substrate.read_revision_payload(head)
        if metadata.byte_authority == "digest-only":
            manifest = payload.get("state_manifest")
            if (
                "workspace" in commit.tree
                or not isinstance(manifest, dict)
                or manifest.get("byte_authority") != "digest-only"
            ):
                raise InvalidRepositoryStateError(
                    "Selected digest-only workspace revision has contradictory byte authority."
                )
            return None, payload
        if metadata.byte_authority != "tree-backed" or metadata.git_tree_oid is None:
            raise InvalidRepositoryStateError("Selected workspace revision does not carry a supported workspace tree.")
        entry = commit.tree["workspace"]
        if entry.filemode != pygit2.GIT_FILEMODE_TREE or str(entry.id) != metadata.git_tree_oid:
            raise InvalidRepositoryStateError("Selected workspace tree disagrees with its revision metadata.")
        return metadata.git_tree_oid, payload
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(f"Cannot resolve selected workspace revision {head!r}: {exc}") from exc


def resolve_selected_workspace_tree(
    substrate: SubstrateStore,
    *,
    world_oid: str,
    binding: str,
    store_id: str,
    resource_id: str,
    head: str,
) -> SelectedWorkspaceTree | None:
    """Validate selected input; only an explicit digest-only revision has no tree.

    Tree correspondence is checked on every reconstruction, even when a rendered
    cache already exists. The cache never supplies authority for missing objects.
    """
    try:
        tree_oid, payload = workspace_tree_metadata(substrate, store_id=store_id, resource_id=resource_id, head=head)
        if tree_oid is None:
            return None
        substrate._validate_tree_backed_correspondence(tree_oid=tree_oid, payload=payload)
        # Correspondence validates the manifest's shape and exact path set.
        # Validate those same paths before any rendered cache can be used.
        manifest = payload["state_manifest"]
        assert isinstance(manifest, dict)
        entries = manifest["entries"]
        assert isinstance(entries, list)
        for item in entries:
            assert isinstance(item, dict)
            path = item["path"]
            assert isinstance(path, str)
            if normalize_workspace_relative_path(path).as_posix() != path:
                raise InvalidRepositoryStateError(f"Selected workspace has an invalid path: {path!r}.")
        return SelectedWorkspaceTree(
            repo=substrate.repo,
            world_oid=world_oid,
            binding=binding,
            store_id=store_id,
            resource_id=resource_id,
            head=head,
            tree_oid=tree_oid,
        )
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(
            f"Cannot reconstruct selected workspace {binding!r} at world {world_oid!r}: {exc}"
        ) from exc


def _selected_workspace_files(source: SelectedWorkspaceTree) -> Iterator[tuple[str, bytes, int]]:
    def walk(tree: pygit2.Tree, prefix: str = "") -> Iterator[tuple[str, bytes, int]]:
        for entry in sorted_tree_entries(tree):
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            if not isinstance(path, str) or normalize_workspace_relative_path(path).as_posix() != path:
                raise InvalidRepositoryStateError(f"Selected workspace has an invalid path: {path!r}.")
            if entry.filemode == pygit2.GIT_FILEMODE_TREE:
                yield from walk(require_tree(source.repo, entry.id, context=path), path)
            elif entry.filemode in (pygit2.GIT_FILEMODE_BLOB, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE):
                blob = require_blob(source.repo, entry.id, context=path)
                yield path, bytes(blob.data), int(entry.filemode)
            else:
                raise InvalidRepositoryStateError(f"Selected workspace has an unsupported file mode at {path!r}.")

    try:
        tree = require_tree(source.repo, pygit2.Oid(hex=source.tree_oid), context="selected workspace tree")
        yield from walk(tree)
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(f"Cannot read selected workspace tree {source.tree_oid!r}: {exc}") from exc


def _workspace_files(store: Store, ref: str, source: SelectedWorkspaceTree | None) -> Iterator[tuple[str, bytes, int]]:
    if source is not None:
        yield from _selected_workspace_files(source)
        return
    for path, _oid, mode in store.list_workspace_files(ref):
        content = store.read_workspace_file(ref, path)
        if content is not None:
            yield path, content, mode


def _default_snapshots_root(store: Store) -> Path:
    return Path(store.repo_path) / "runtime" / "snapshots"


def _metadata_payload(*, ref: str, tree_oid: str, file_count: int) -> dict[str, object]:
    return {
        "schema_version": 1,
        "ref": ref,
        "workspace_tree_oid": tree_oid,
        "file_count": file_count,
        "complete": True,
        "rendered_at": time.time(),
    }


def _write_snapshot_contents(store: Store, ref: str, root: Path, source: SelectedWorkspaceTree | None) -> int:
    file_count = 0
    for path, content, mode in _workspace_files(store, ref, source):
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        destination.chmod(stat.S_IMODE(mode))
        file_count += 1
    return file_count


def _validate_snapshot(
    store: Store,
    ref: str,
    *,
    root: Path,
    metadata_path: Path,
    tree_oid: str,
    source: SelectedWorkspaceTree | None,
) -> int:
    if not root.is_dir() or not metadata_path.is_file():
        raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} is incomplete.")
    try:
        metadata = json.loads(metadata_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} has invalid metadata.") from exc
    if (
        not isinstance(metadata, dict)
        or metadata.get("workspace_tree_oid") != tree_oid
        or metadata.get("complete") is not True
    ):
        raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} does not match the requested tree.")

    expected_paths: set[str] = set()
    expected_count = 0
    for path, content, mode in _workspace_files(store, ref, source):
        expected_paths.add(path)
        candidate = root / path
        if not candidate.is_file() or candidate.is_symlink():
            raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} is missing {path!r}.")
        if candidate.read_bytes() != content:
            raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} has stale content at {path!r}.")
        if stat.S_IMODE(candidate.stat().st_mode) != stat.S_IMODE(mode):
            raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} has stale mode at {path!r}.")
        expected_count += 1

    actual_paths = {candidate.relative_to(root).as_posix() for candidate in root.rglob("*") if not candidate.is_dir()}
    if actual_paths != expected_paths:
        raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} contains unexpected files.")
    if metadata.get("file_count") != expected_count:
        raise RuntimeError(f"Workspace snapshot cache for tree {tree_oid} has invalid file count metadata.")
    return expected_count


def render_workspace_snapshot(
    store: Store,
    ref: str,
    *,
    snapshots_root: Path | None = None,
    selected_source: SelectedWorkspaceTree | None = None,
) -> WorkspaceSnapshot:
    """Own publication and pruning together, then hand the pin to the carrier."""
    if snapshots_root is None and (installation := store._installation) is not None:
        from vcs_core._installation import maintain_installation

        with maintain_installation(installation.workspace_id) as owner:
            current = owner.installation
            if (
                current.root != installation.root
                or current.record.operation_id != installation.record.operation_id
                or current.record.pending_disposal is not None
                or current.record.pending_restore is not None
                or current.record.active_attachment is None
                or current.record.active_attachment != installation.record.active_attachment
                or installation.attachment is None
            ):
                raise InvalidRepositoryStateError("Workspace changed before rendering. Reopen the current checkout.")
            return _render_snapshot(store, ref, snapshots_root, selected_source)
    return _render_snapshot(store, ref, snapshots_root, selected_source)


def _render_snapshot(
    store: Store,
    ref: str,
    snapshots_root: Path | None,
    selected_source: SelectedWorkspaceTree | None,
) -> WorkspaceSnapshot:
    """Keep control sidecars beside root so the carrier sees only workspace files."""
    tree_oid = selected_source.tree_oid if selected_source is not None else store._get_workspace_tree_oid(ref)
    if tree_oid is None:
        raise ValueError(f"Cannot resolve workspace tree for {ref!r}.")

    root_parent = (snapshots_root or _default_snapshots_root(store)) / str(tree_oid)
    installation = store._installation if snapshots_root is None else None
    root = root_parent / "root"
    metadata_path = root_parent / "metadata.json"
    if installation is not None:
        if contains_mount(root_parent.parent.parent):
            raise InvalidRepositoryStateError("Workspace snapshot cache contains a mounted directory.")
        for path in (root_parent.parent.parent, root_parent.parent, root_parent, root, metadata_path):
            if path.is_symlink():
                raise InvalidRepositoryStateError(f"Refusing linked workspace snapshot path {path}")
    if root_parent.exists():
        pin = None if installation is None else pin_snapshot(installation, root_parent, str(tree_oid))
        try:
            file_count = _validate_snapshot(
                store, ref, root=root, metadata_path=metadata_path, tree_oid=str(tree_oid), source=selected_source
            )
        except BaseException:
            if pin is not None:
                pin.close()
            raise
        return WorkspaceSnapshot(
            root=root, metadata_path=metadata_path, tree_oid=str(tree_oid), file_count=file_count, pin=pin
        )

    snapshots_base = root_parent.parent
    snapshots_base.mkdir(parents=True, exist_ok=True)
    temp_parent = snapshots_base / f".tmp-{tree_oid}-{uuid.uuid4().hex}"
    temp_root = temp_parent / "root"
    temp_metadata = temp_parent / "metadata.json"
    temp_root.mkdir(parents=True, exist_ok=False)
    try:
        if installation is not None:
            record_snapshot(installation, temp_parent, str(tree_oid))
        file_count = _write_snapshot_contents(store, ref, temp_root, selected_source)
        temp_metadata.write_text(
            json.dumps(_metadata_payload(ref=ref, tree_oid=str(tree_oid), file_count=file_count), sort_keys=True)
        )
        try:
            if installation is None:
                temp_parent.rename(root_parent)
            else:
                rename_exclusive(temp_parent, root_parent)
        except FileExistsError:
            if installation is not None:
                raise InvalidRepositoryStateError("Unexpected occupant at the selected snapshot path.") from None
            shutil.rmtree(temp_parent, ignore_errors=True)
            file_count = _validate_snapshot(
                store, ref, root=root, metadata_path=metadata_path, tree_oid=str(tree_oid), source=selected_source
            )
    except Exception:
        shutil.rmtree(temp_parent, ignore_errors=True)
        raise

    return WorkspaceSnapshot(
        root=root,
        metadata_path=metadata_path,
        tree_oid=str(tree_oid),
        file_count=file_count,
        pin=None if installation is None else pin_snapshot(installation, root_parent, str(tree_oid)),
    )
