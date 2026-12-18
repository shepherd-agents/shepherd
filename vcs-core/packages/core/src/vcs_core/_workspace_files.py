"""Read one selected workspace file and validate a single isolated replacement."""

from __future__ import annotations

import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2

from vcs_core import _regular_file
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._physical_files import observe
from vcs_core._pygit2_helpers import require_blob, require_tree
from vcs_core._selected_workspace_input import selected_workspace_authority
from vcs_core._workspace_checkout import CheckoutRequirement, pending_checkout
from vcs_core._workspace_materialization import read_checkpoint_identity
from vcs_core._workspace_snapshot import workspace_tree_metadata

if TYPE_CHECKING:
    from vcs_core.types import WorkspaceChange
    from vcs_core.vcscore import VcsCore

_MAXIMUM = 1024 * 1024


def _manifest_entry(payload: dict[str, object], path: str) -> tuple[int, str] | None:
    """Verify a single entry in the digest-checked workspace manifest."""
    manifest = payload.get("state_manifest")
    if not isinstance(manifest, dict) or manifest.get("byte_authority") != "tree-backed":
        raise InvalidRepositoryStateError("Selected workspace has no tree-backed manifest.")
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise InvalidRepositoryStateError("Selected workspace has no file manifest.")
    matches = [item for item in entries if isinstance(item, dict) and item.get("path") == path]
    if not matches:
        return None
    if len(matches) == 1:
        item = matches[0]
        if item.get("state") == "deleted":
            return None
        mode, digest = item.get("mode"), item.get("content_digest")
        if item.get("state") == "present" and type(mode) is int and isinstance(digest, str):
            return mode, digest
    raise InvalidRepositoryStateError(f"Invalid manifest entry for {path!r}.")


def _tree_file(
    repo: pygit2.Repository,
    tree_oid: str,
    path: str,
    maximum: int,
    *,
    writable: bool,
    allow_missing_parent: bool = False,
    payload: dict[str, object] | None = None,
) -> bytes | None:
    entry = checked_tree_entry(
        repo,
        tree_oid,
        path,
        maximum=maximum,
        writable=writable,
        allow_missing_parent=allow_missing_parent,
        payload=payload,
    )
    return None if entry is None else entry[0]


def checked_tree_entry(
    repo: pygit2.Repository,
    tree_oid: str,
    path: str,
    *,
    maximum: int | None,
    writable: bool,
    allow_missing_parent: bool,
    payload: dict[str, object] | None,
) -> tuple[bytes, int] | None:
    """Distinguish absence from a blocked path or missing object in a validated tree."""
    expected = _manifest_entry(payload, path) if payload is not None else None
    tree = require_tree(repo, pygit2.Oid(hex=tree_oid), context="workspace input")
    *ancestors, leaf = path.split("/")
    for part in ancestors:
        _regular_file.reject_alias(part, (e.name for e in tree if e.name is not None))
        if part not in tree:
            if expected is not None:
                raise InvalidRepositoryStateError(f"Missing parent of selected file {path!r}.")
            if allow_missing_parent:
                return None
            raise FileNotFoundError(
                f"directory {part!r} absent from selected workspace for {path!r}. "
                "Choose a file under an existing selected directory."
            )
        entry = tree[part]
        if entry.filemode != pygit2.GIT_FILEMODE_TREE:
            raise NotADirectoryError(f"file blocks directory {part!r}")
        tree = require_tree(repo, entry.id, context=path)
    _regular_file.reject_alias(leaf, (e.name for e in tree if e.name is not None))
    if leaf not in tree:
        if expected is not None:
            raise InvalidRepositoryStateError(f"Missing selected file {path!r}.")
        return None
    entry = tree[leaf]
    if entry.filemode == pygit2.GIT_FILEMODE_TREE:
        raise IsADirectoryError(path)
    if entry.filemode != pygit2.GIT_FILEMODE_BLOB and (
        writable or entry.filemode != pygit2.GIT_FILEMODE_BLOB_EXECUTABLE
    ):
        raise ValueError(f"unsupported workspace mode for {path!r}, expected a regular non-executable target")
    try:
        kind, size = repo.odb.read_header(entry.id)
    except (ValueError, KeyError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(f"Missing selected object for {path!r}.") from exc
    if kind != pygit2.GIT_OBJECT_BLOB:
        raise InvalidRepositoryStateError(f"Selected file {path!r} does not name a blob.")
    if maximum is not None and size > maximum:
        raise ValueError(f"file exceeds {maximum} bytes")
    blob = require_blob(repo, entry.id, context=path)
    if blob.size != size:
        raise InvalidRepositoryStateError(f"Selected file {path!r} changed during read.")
    data = bytes(blob.data)
    if payload is not None and expected != (entry.filemode, _regular_file.digest(data)):
        raise InvalidRepositoryStateError(f"Selected file {path!r} disagrees with its manifest.")
    return data, int(entry.filemode)


@dataclass(frozen=True)
class WorkspaceFileInput:
    """Exact file bytes under one selected head. No access to the checkout by default."""

    path: str
    maximum: int
    selected: bytes | None = field(repr=False)
    local: bytes | None = field(repr=False)
    basis: tuple[str, str, str, str]
    writable: bool
    permissions: int | None = None
    attachment_id: str | None = field(default=None, repr=False)

    def _check(self, owner: VcsCore, root: Path, expected: list[WorkspaceChange]) -> None:
        if not self.writable:
            raise PermissionError("a writable workspace input is required")
        if self != read_workspace_file(
            owner, self.path, self.maximum, self.basis, writable=True, local=self.local is not None
        ):
            raise ValueError("workspace input changed before retention")
        if root == Path(owner._workspace).resolve() or root.is_symlink():
            raise ValueError("writer requires an isolated workspace")
        scopes = [
            scope
            for scope in owner._active_scopes.values()
            if scope.name != owner.ground.name and owner.overlay_mount_path_for_scope(scope) == root
        ]
        if len(scopes) != 1 or owner.overlay_changes_for_scope(scopes[0]) != expected:
            raise ValueError("isolated candidate has an unexpected file delta")

    def write(self, owner: VcsCore, root: Path, data: bytes) -> None:
        """Write only into an isolated live carrier with a clean starting delta."""
        with owner._lock, owner._patch_manager.guard():
            self._check(owner, root, [])
            _regular_file.replace_regular(
                root, self.path, self.maximum, _regular_file.digest(self.selected), _regular_file.digest(data), data
            )
            self.verify(owner, root, data)

    def command(self, owner: VcsCore, root: Path, expected_digest: str) -> list[str]:
        """Prepare a confined invocation of the same writer, with data sent on stdin."""
        with owner._lock, owner._patch_manager.guard():
            self._check(owner, root, [])
        return [
            sys.executable,
            "-I",
            "-B",
            "-S",
            _regular_file.__file__,
            self.path,
            str(self.maximum),
            _regular_file.digest(self.selected),
            expected_digest,
        ]

    def verify(self, owner: VcsCore, root: Path, data: bytes) -> None:
        """Prove a no-op or the exact requested delta, including bytes and Git mode."""
        with owner._lock, owner._patch_manager.guard():
            self._check(owner, root, [] if self.selected == data else [(self.path, data)])
            if _regular_file.read_regular(root, self.path, self.maximum) != data:
                raise ValueError("written bytes differ from the admitted proposal")


def read_workspace_file(
    owner: VcsCore, path: str, maximum: int, basis: tuple[str, str, str, str], *, writable: bool, local: bool
) -> WorkspaceFileInput:
    """Resolve one immutable Git tree under publication ownership, never stale physical bytes."""
    _regular_file.validate_path(path)
    if type(maximum) is not int or not 0 <= maximum <= _MAXIMUM:
        raise ValueError("invalid workspace file byte limit")
    from vcs_core._project_storage import physical_ownership

    # Local capture and its retention checks observe a verified attachment in
    # the same order as push. Release the writer lock before executing a task.
    with (
        owner._lock,
        physical_ownership(owner.store) if local else nullcontext(),
        owner._patch_manager.guard(),
        owner._world_storage()._publication_ownership.hold(),
    ):
        authority = selected_workspace_authority(owner)
        if authority is None:
            raise InvalidRepositoryStateError("No selected workspace revision.")
        manager, world, current, substrate = authority
        if (current.binding, current.store_id, current.resource_id, current.head) != basis:
            raise ValueError("workspace file requires the current selected workspace binding state")
        tree_oid, manifest = workspace_tree_metadata(
            substrate, store_id=current.store_id, resource_id=current.resource_id, head=current.head
        )
        scalar = owner.store
        if tree_oid is None:
            # Only an explicitly verified digest-only binding can reach this fallback.
            oid = scalar._get_workspace_tree_oid(scalar.GROUND_REF)
            if oid is None:
                raise InvalidRepositoryStateError("selected workspace has no readable scalar tree")
            selected = _tree_file(scalar._repo, str(oid), path, maximum, writable=writable)
        else:
            selected = _tree_file(substrate.repo, tree_oid, path, maximum, writable=writable, payload=manifest)
        physical = None
        permissions = None
        attachment_id = None
        if local:
            _, baseline = read_checkpoint_identity(scalar._repo)
            identity = baseline["identity"]
            assert isinstance(identity, dict)
            if identity["binding"] != current.binding or identity["resource_id"] != current.resource_id:
                raise InvalidRepositoryStateError("workspace checkpoint belongs to a different resource")
            original = _tree_file(
                scalar._repo, identity["tree_oid"], path, maximum, writable=True, allow_missing_parent=True
            )
            observed = observe(Path(owner._workspace), path, maximum=maximum)
            if observed.is_unsupported:
                raise ValueError(
                    f"unsupported checkout path {path!r}: {observed.detail or observed.kind}. "
                    "Symbolic links and non-regular files are unsupported."
                )
            if observed.kind == "file" and observed.mode != pygit2.GIT_FILEMODE_BLOB:
                raise ValueError(f"expected a non-executable regular file at {path!r}")
            permissions = observed.permissions
            modes = identity["physical_modes"]
            assert isinstance(modes, dict)
            saved = modes.get(path)
            if original is not None and saved not in (0o600, 0o644):
                raise InvalidRepositoryStateError(f"Invalid saved permissions at {path!r}.")
            if original is None and selected is not None:
                # A creation captured before a first push already carries a mode.
                prior = pending_checkout(world, identity.get("world_oid"), manager.read_world).get(path)
                if prior is not None:
                    saved = CheckoutRequirement.parse(prior).permissions
            if permissions is not None and saved is not None and permissions != saved:
                raise ValueError(
                    f"Permission drift at {path!r}: found {permissions:04o}, expected {saved:04o}. "
                    "Review the local permissions and restore the saved mode before capturing this edit."
                )
            attachment_id = getattr(owner, "_attachment_id", None)
            physical = observed.content
            if physical is None:
                raise FileNotFoundError(f"no local file at {path!r}")
            if selected not in (original, physical):
                raise ValueError(
                    f"local file conflicts with selected changes at {path!r}. Save your local edit outside the project, "
                    "review the selected version and finish its checkout before capturing the saved edit."
                )
        return WorkspaceFileInput(path, maximum, selected, physical, basis, writable, permissions, attachment_id)
