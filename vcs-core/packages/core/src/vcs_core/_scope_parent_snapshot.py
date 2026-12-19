"""Capture and check the effective parent tree around an isolated scope fork.

This is the existing nested-operation dirt guard, not a new scope-preparation
record or restoration protocol. Lifecycle coordination retains publication ownership.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vcs_core._errors import ParentWorkingTreeDivergedError
from vcs_core._parent_tree_manifest import capture_parent_tree_manifest, diff_parent_tree_manifest

if TYPE_CHECKING:
    from vcs_core.types import ScopeInfo
    from vcs_core.vcscore import VcsCore


def _capture_parent_tree_manifest_for_fork(
    owner: VcsCore,
    *,
    scope: ScopeInfo,
    parent: ScopeInfo,
    isolated: bool,
) -> tuple[str, str] | None:
    from vcs_core._vcscore_runtime import _nested_operations_enabled

    if not isolated or not _nested_operations_enabled():
        return None
    filesystem = owner._filesystem_overlay_substrate()
    if filesystem is None:
        return None
    parent_layer = owner._overlay_base_scope_name(parent)
    parent_root = filesystem.overlay_mount_path(parent_layer)
    if parent_root is None:
        return None
    if not parent_root.is_dir():
        return None
    manifest = capture_parent_tree_manifest(parent_root, layer_name=parent_layer)
    if _is_root_only_unverifiable_manifest(manifest):
        return None
    key = (scope.ref, scope.instance_id)
    owner._parent_tree_manifests[key] = manifest
    return key


def _is_root_only_unverifiable_manifest(manifest: Any) -> bool:
    if len(manifest.entries) != 1:
        return False
    entry = next(iter(manifest.entries.values()))
    return entry.kind == "unverifiable" and entry.path in {"", "."}


def _assert_parent_tree_manifest_clean(owner: VcsCore, scope: ScopeInfo) -> None:
    from vcs_core._vcscore_runtime import _nested_operations_enabled

    if not _nested_operations_enabled():
        return
    manifest = owner._parent_tree_manifests.get((scope.ref, scope.instance_id))
    if manifest is None:
        return
    filesystem = owner._filesystem_overlay_substrate()
    if filesystem is None:
        return
    parent_root = filesystem.overlay_mount_path(manifest.layer_name)
    if parent_root is None:
        return
    divergences = diff_parent_tree_manifest(manifest, parent_root)
    if not divergences:
        return
    sample = ", ".join(f"{divergence.path or '.'} ({divergence.reason})" for divergence in divergences[:5])
    remainder = len(divergences) - min(len(divergences), 5)
    suffix = f", and {remainder} more" if remainder > 0 else ""
    raise ParentWorkingTreeDivergedError(
        f"Parent working tree changed after scope {scope.name!r} was forked: {sample}{suffix}. "
        f"Record the parent's changes through vcs-core and fork fresh, or discard child scope {scope.name!r}; "
        "discard archives the child scope, it does not delete recorded parent history."
    )
