"""Resolve original scope identities recorded by an authority transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core.types import ScopeInfo

if TYPE_CHECKING:
    from vcs_core._authority import PendingAuthoritySettlement
    from vcs_core.vcscore import VcsCore


def _pending_scope(owner: VcsCore, pending: PendingAuthoritySettlement) -> ScopeInfo:
    return _scope_from_pending(
        owner,
        name=pending.scope_name,
        ref=pending.scope_ref,
        instance_id=pending.scope_instance_id,
        world_id=pending.scope_world_id,
    )


def _pending_parent_scope(owner: VcsCore, pending: PendingAuthoritySettlement) -> ScopeInfo:
    return _scope_from_pending(
        owner,
        name=pending.parent_scope_name,
        ref=pending.parent_scope_ref,
        instance_id=pending.parent_scope_instance_id,
        world_id=pending.parent_scope_world_id,
    )


def _scope_from_pending(
    owner: VcsCore,
    *,
    name: str,
    ref: str,
    instance_id: str,
    world_id: str | None,
) -> ScopeInfo:
    if owner._ground is not None and name == owner._ground.name and ref == owner._ground.ref:
        return owner._ground
    active = owner._active_scopes.get(name)
    if active is not None and active.ref == ref and active.instance_id == instance_id:
        return active
    return ScopeInfo(name=name, ref=ref, instance_id=instance_id, creation_oid="", world_id=world_id)
