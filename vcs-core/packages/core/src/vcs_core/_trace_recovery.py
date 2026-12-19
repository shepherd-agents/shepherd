"""Read-only recovery of an interrupted run's terminal trace append."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._world_substrate_adapters import TRACE_SUBSTRATE_KIND, TaskTraceSubstrateDriver, _trace_revision_payload
from vcs_core._world_types import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Mapping

    from vcs_core.vcscore import VcsCore


def find_trace_revision(mg: VcsCore, *, run_ref: str, payload: Mapping[str, object]) -> str | None:
    """Find a unique completed append in the selected ground trace history.

    A crash may lose the returned head before the caller can record it. A later
    append can advance ground, while other scopes can have unpublished siblings.
    Follow only verified trace parents and check the entire chain for conflicts.
    This scan is for explicit recovery under the active session lock.
    """
    if not isinstance(run_ref, str) or not run_ref or payload.get("run_ref") != run_ref:
        raise ValueError("Trace recovery requires the exact run identity in the payload.")
    expected = _trace_revision_payload(dict(payload))
    with mg._lock:
        if mg._ground is None:
            raise InvalidRepositoryStateError("Trace recovery requires an active workspace.")
        try:
            return _find_selected_append(mg, expected)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidRepositoryStateError("Cannot verify selected trace history.") from exc


def _find_selected_append(mg: VcsCore, expected: dict[str, object]) -> str | None:
    driver = TaskTraceSubstrateDriver()
    selected = mg.read_selected_binding_revision_with_head(driver.binding)
    if selected is None:
        return None
    manager = mg._world_storage()
    store = manager.store(driver.store_id)
    if (
        selected.store_id != driver.store_id
        or selected.resource_id != store.identity.resource_id
        or store.identity.kind != TRACE_SUBSTRATE_KIND
    ):
        raise InvalidRepositoryStateError("Selected trace identity disagrees with the installed store.")

    expected_digest = canonical_digest(expected)
    match = None
    head = selected.head
    while True:
        revision = store.validate_prepared_revision(head, evidence_resolver=manager.world_store.resolve_evidence_ref)
        transition = revision.transition
        if (
            transition.binding != driver.binding
            or transition.driver != driver.driver_id
            or transition.driver_version != driver.driver_version
            or transition.base_heads != revision.parent_heads
            or len(revision.parent_heads) > 1
        ):
            raise InvalidRepositoryStateError("Invalid trace revision ancestry.")
        actual = store.read_revision_payload(head)
        if any(actual.get(field) == expected[field] for field in ("run_ref", "trace_owner_id", "frontier_id")):
            if transition.semantic_op != "task-trace-append" or revision.payload_digest != expected_digest:
                raise InvalidRepositoryStateError("Conflicting trace revision for this run.")
            if match is not None:
                raise InvalidRepositoryStateError("Multiple terminal trace revisions for this run.")
            match = head
        if not revision.parent_heads:
            return match
        (head,) = revision.parent_heads
