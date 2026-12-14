"""SelectedBindingReader — selected and exact-head substrate revision reads.

The R3 extraction in ``docs/readiness/execplans/2026-09-28-vcscore-selected-binding-reader.md``
moved these reads out of ``QueryService``. The component receives exactly three capabilities
and no session state:

* ``world_storage`` — the lazy world-storage manager accessor;
* ``world_oid`` — the scope-to-current-world-commit resolver (ground when ``None``);
* ``bindings`` — the live binding map, consulted only for the unselected-binding
  ``store_id`` fallback of :meth:`SelectedBindingReader.read_binding_revision`.

It reads through the manager's world and substrate-store surfaces and never publishes,
selects, admits or retains. ``QueryService`` composes it and ``VcsCore`` delegates to that.

Failure handoff: argument, identity and malformed-record refusals propagate from the owning
store unchanged. A caller-named exact head that is not a Git object id raises
:class:`MalformedRevisionHeadError` (a ``ValueError``); one that names no object in the store
raises :class:`UnknownRevisionHeadError` (a ``KeyError``). Selected heads come from a
published world snapshot, so a missing selected head is a custody fault and is not
translated here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pygit2

from vcs_core._errors import MalformedRevisionHeadError, UnknownRevisionHeadError
from vcs_core.types import SelectedBindingRevision

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._world_storage_manager import WorldStorageManager
    from vcs_core._world_types import SubstrateHead
    from vcs_core.types import BoundSubstrate, ScopeInfo


class SelectedBindingReader:
    """Read-only selected-binding and exact-head revision reads for one VcsCore session."""

    def __init__(
        self,
        *,
        world_storage: Callable[[], WorldStorageManager],
        world_oid: Callable[[ScopeInfo | None], str | None],
        bindings: Callable[[], Mapping[str, BoundSubstrate]],
    ) -> None:
        self._world_storage = world_storage
        self._world_oid = world_oid
        self._bindings = bindings

    def read_selected_binding_revision(
        self,
        binding_name: str,
        *,
        scope: ScopeInfo | None = None,
    ) -> dict[str, object] | None:
        """Read the current selected revision payload for one binding.

        This is the generic read-only twin of ``read_trace_revision(head=None)``:
        it resolves the current world for ``scope`` (ground when omitted), finds
        the selected head for ``binding_name``, and reads that head's payload
        through the owning substrate store. It does not expose world-store
        internals or compose identity on behalf of callers.
        """
        if not binding_name:
            raise ValueError("binding_name is required")
        selected = self.read_selected_binding_revision_with_head(binding_name, scope=scope)
        return None if selected is None else selected.payload

    def read_selected_binding_revision_with_head(
        self,
        binding_name: str,
        *,
        scope: ScopeInfo | None = None,
    ) -> SelectedBindingRevision | None:
        """Read the current selected revision payload and selected-head identity."""
        if not binding_name:
            raise ValueError("binding_name is required")
        resolved = self._resolve_selected(binding_name, scope)
        if resolved is None:
            return None
        store, selected = resolved
        return SelectedBindingRevision(
            binding=selected.binding,
            store_id=selected.store_id,
            resource_id=selected.resource_id,
            head=selected.head,
            payload=store.read_revision_payload(selected.head),
        )

    def read_selected_binding_json_entry(
        self,
        binding_name: str,
        path: str,
        *,
        scope: ScopeInfo | None = None,
    ) -> dict[str, object] | None:
        """Read one JSON-object blob from the selected revision for a binding."""
        if not binding_name:
            raise ValueError("binding_name is required")
        resolved = self._resolve_selected(binding_name, scope)
        if resolved is None:
            return None
        store, selected = resolved
        return store.read_revision_json_entry(selected.head, path)

    def read_selected_binding_json_entries(
        self,
        binding_name: str,
        prefix: str,
        *,
        scope: ScopeInfo | None = None,
    ) -> tuple[tuple[str, dict[str, object]], ...]:
        """Read JSON-object blobs under a prefix from the selected revision for a binding."""
        if not binding_name:
            raise ValueError("binding_name is required")
        resolved = self._resolve_selected(binding_name, scope)
        if resolved is None:
            return ()
        store, selected = resolved
        return store.read_revision_json_entries(selected.head, prefix)

    def read_binding_revision(
        self,
        binding_name: str,
        head: str,
        *,
        scope: ScopeInfo | None = None,
        store_id: str | None = None,
        resource_id: str | None = None,
    ) -> dict[str, object]:
        """Read a specific substrate revision head for a known binding.

        The current selected world is used only to validate the binding's live
        store/resource identity when possible; the payload is read from
        ``head`` directly, so old selected heads remain dereferenceable.
        """
        if not binding_name:
            raise ValueError("binding_name is required")
        if not head:
            raise ValueError("head is required")
        manager = self._world_storage()
        selected = self.read_selected_binding_revision_with_head(binding_name, scope=scope)
        resolved_store_id = store_id
        if selected is not None:
            if store_id is not None and selected.store_id != store_id:
                raise ValueError(
                    f"binding {binding_name!r} selected store_id {selected.store_id!r} "
                    f"does not match expected {store_id!r}"
                )
            if resource_id is not None and selected.resource_id != resource_id:
                raise ValueError(
                    f"binding {binding_name!r} selected resource_id {selected.resource_id!r} "
                    f"does not match expected {resource_id!r}"
                )
            resolved_store_id = selected.store_id
        if resolved_store_id is None:
            bound = self._bindings().get(binding_name)
            driver = None if bound is None else bound.instance
            resolved_store_id = getattr(driver, "store_id", None)
        if resolved_store_id is None:
            raise ValueError(f"store_id is required to read unselected binding {binding_name!r}")
        store = manager.store(resolved_store_id)
        if resource_id is not None and store.identity.resource_id != resource_id:
            raise ValueError(
                f"store {resolved_store_id!r} resource_id {store.identity.resource_id!r} "
                f"does not match expected {resource_id!r}"
            )
        return _read_exact_revision_payload(store, resolved_store_id, head)

    def read_trace_revision(
        self, head: str | None = None, *, scope: ScopeInfo | None = None
    ) -> dict[str, object] | None:
        """Read one durable trace-revision payload (B4b slice 3 W1).

        The inspection read the dialect's ``run.trace`` surface rides — the
        ``world_oid`` precedent: read-only, never composition. An explicit
        ``head`` reads that revision; ``head=None`` resolves the trace
        binding's currently selected head on ``scope``'s current world
        (ground when ``None``). Returns ``None`` when no world or no trace
        head exists yet. Payloads are digest-validated on read
        (``read_revision_payload`` — a torn payload is loud).
        """
        manager = self._world_storage()
        if head is None:
            return self.read_selected_binding_revision("trace", scope=scope)
        return _read_exact_revision_payload(manager.store("store_trace"), "store_trace", head)

    def _resolve_selected(
        self, binding_name: str, scope: ScopeInfo | None
    ) -> tuple[SubstrateStore, SubstrateHead] | None:
        """Resolve the head ``scope``'s current world selects for ``binding_name`` and its store.

        The one lookup every selected read shares: world-storage manager, current world for
        ``scope`` (ground when ``None``), the snapshot's head for the binding, then the store
        that head names. ``None`` when there is no world yet or the world does not select the
        binding; each caller maps that to its own absent value.
        """
        manager = self._world_storage()
        world = self._world_oid(scope)
        if world is None:
            return None
        selected = manager.read_world(world).snapshot.by_binding().get(binding_name)
        if selected is None:
            return None
        return manager.store(selected.store_id), selected


def _read_exact_revision_payload(store: SubstrateStore, store_id: str, head: str) -> dict[str, object]:
    """Read a caller-named head, naming the two failures the Git lookup would raise bare.

    The checks mirror the first step of ``SubstrateStore.read_revision_payload`` (parse the
    object id, then look the object up), so every other outcome is the store's own.
    """
    try:
        oid = pygit2.Oid(hex=head)
    except ValueError as exc:
        raise MalformedRevisionHeadError(
            f"revision head {head!r} for substrate store {store_id!r} is not a Git object id"
        ) from exc
    if store.repo.get(oid) is None:
        raise UnknownRevisionHeadError(f"substrate store {store_id!r} has no revision head {head!r}")
    return store.read_revision_payload(head)
