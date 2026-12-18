"""Resolve ground workspace sources before activation and materialization."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError

if TYPE_CHECKING:
    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._workspace_snapshot import SelectedWorkspaceTree
    from vcs_core._world_storage_manager import WorldStorageManager
    from vcs_core._world_types import SubstrateHead, SubstrateRevisionMetadata
    from vcs_core.vcscore import VcsCore


def selected_workspace_authority(
    owner: VcsCore,
    *,
    ref: str | None = None,
) -> tuple[WorldStorageManager, str, SubstrateHead, SubstrateStore] | None:
    """Resolve the requested scope, defaulting to the ground workspace authority.

    Preserve initial scalar state and explicitly digest-only revisions. Once
    a selected tree exists, missing metadata or objects are refusal, never a
    reason to reconstruct stale scalar ground.
    """
    from vcs_core._world_storage_installation import default_world_storage_exists, default_world_storage_root
    from vcs_core._world_storage_records import DEFAULT_GROUND_REF

    if owner._world_storage_manager is None and not default_world_storage_exists(owner._repo_path):
        if default_world_storage_root(owner._repo_path).exists():
            raise InvalidRepositoryStateError("Selected world installation is missing its store registry.")
        return None
    manager = owner._world_storage()
    world_oid = owner._current_v2_world_oid(manager, ref if ref is not None else DEFAULT_GROUND_REF)
    if world_oid is None:
        return None
    try:
        world = manager.read_world(world_oid)
        try:
            selected = world.snapshot.head_for("workspace")
        except KeyError:
            return None
        substrate = manager.store(selected.store_id)
        if selected.kind != substrate.identity.kind or selected.object_format != substrate.identity.object_format:
            raise InvalidRepositoryStateError(
                "Selected workspace binding disagrees with its store kind or object format."
            )
        return manager, world_oid, selected, substrate
    except (KeyError, ValueError, TypeError) as exc:
        raise InvalidRepositoryStateError(
            f"Cannot resolve selected workspace input at world {world_oid!r}: {exc}"
        ) from exc


def selected_workspace_tree(owner: VcsCore, *, ref: str | None = None) -> SelectedWorkspaceTree | None:
    """Fully verify the selected tree for activation and materialization."""
    from vcs_core._workspace_snapshot import resolve_selected_workspace_tree

    authority = selected_workspace_authority(owner, ref=ref)
    if authority is None:
        item = owner.store._installation
        if ref is None and item is not None and item.record.setup_phase == "complete" and item.record.adoption:
            raise InvalidRepositoryStateError("Managed workspace requires its original selected tree.")
        return None
    manager, world_oid, selected, substrate = authority
    try:
        source = resolve_selected_workspace_tree(
            substrate,
            world_oid=world_oid,
            binding=selected.binding,
            store_id=selected.store_id,
            resource_id=selected.resource_id,
            head=selected.head,
        )
        return None if source is None else replace(source, read_world=manager.read_world)
    except (KeyError, ValueError, TypeError) as exc:
        raise InvalidRepositoryStateError(
            f"Cannot resolve selected workspace input at world {world_oid!r}: {exc}"
        ) from exc


def ground_workspace_head_and_metadata(
    owner: VcsCore,
) -> tuple[WorldStorageManager, str, SubstrateRevisionMetadata] | None:
    """Return ``(manager, head, metadata)`` for the ground world's workspace head.

    Shared lookup for ``_read_v2_workspace_file_for_materialization`` and
    ``_ground_workspace_is_tree_backed``. Returns ``None`` when no default
    world storage exists, the ground authority ref is unset, the world has
    no workspace binding, or metadata cannot be read.
    """
    from vcs_core._world_storage_installation import default_world_storage_exists
    from vcs_core._world_storage_records import DEFAULT_GROUND_REF

    if owner._world_storage_manager is None and not default_world_storage_exists(owner._repo_path):
        return None
    try:
        manager = owner._world_storage()
    except InvalidRepositoryStateError:
        return None
    heads = owner._current_v2_workspace_heads(manager, DEFAULT_GROUND_REF)
    if not heads:
        return None
    head = heads[0]
    substrate = manager.store("store_workspace")
    try:
        metadata = substrate.read_revision_metadata(head)
    except (KeyError, ValueError, InvalidRepositoryStateError):
        return None
    return manager, head, metadata


def materialization_file(owner: VcsCore, path: str) -> tuple[bytes, int] | None:
    """Return ``(content, filemode)`` from the ground v2 workspace tree when tree-backed.

    Tranche 3 byte-source for filesystem materialization. Returns ``None``
    (and the caller falls back to scalar ``Store.read_workspace_file``)
    when:

    - the default world storage installation does not exist yet;
    - the ground authority ref is unset (no v2 ground world published);
    - the world has no workspace binding;
    - the selected substrate revision is digest-only;
    - the path does not resolve in the substrate's workspace tree.
    """
    from vcs_core._substrate_tree_read import read_substrate_workspace_file

    resolved = owner._ground_workspace_head_and_metadata()
    if resolved is None:
        return None
    manager, head, metadata = resolved
    if metadata.byte_authority != "tree-backed":
        return None
    substrate = manager.store("store_workspace")
    return read_substrate_workspace_file(substrate.repo, head, path)


def materialization_uses_tree(owner: VcsCore) -> bool:
    """Return ``True`` when the ground world's workspace head is tree-backed.

    Companion query to ``_read_v2_workspace_file_for_materialization``: the
    filesystem substrate calls this once per materialization to decide
    whether a byte-source miss on a diff path should emit a diagnostic
    warning. Returns ``False`` for digest-only revisions and for any
    situation in which the byte source would also return ``None``.
    """
    resolved = owner._ground_workspace_head_and_metadata()
    return resolved is not None and resolved[2].byte_authority == "tree-backed"
