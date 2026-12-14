"""Immutable world evidence and operation identity for retained selection."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._vcscore_seal import _required_snapshot_head, _validate_handoff_head
from vcs_core._world_types import canonical_digest

if TYPE_CHECKING:
    from vcs_core._vcscore_seal import ValidatedRetainedWorkspace
    from vcs_core._world_storage_manager import WorldStorageManager
    from vcs_core._world_types import SubstrateHead, WorldCommit
    from vcs_core.types import SealCandidateHandoff


def _validate_retained_selection_world(
    manager: WorldStorageManager,
    *,
    retained: ValidatedRetainedWorkspace,
    operation_id: str,
    parent_world_before: str,
    parent_world_after: str,
    archived_retained: tuple[ValidatedRetainedWorkspace, ...] = (),
) -> None:
    handoff = retained.loaded.handoff
    world = manager.read_world(parent_world_after)
    transition = world.transition
    if transition.get("operation_id") != operation_id:
        raise InvalidRepositoryStateError("retained output selection world operation_id disagrees with settlement")
    if transition.get("semantic_op") != "retained-output-selection":
        raise InvalidRepositoryStateError("retained output selection world has unexpected semantic operation")
    if transition.get("handoff_ref") != handoff.handoff_ref:
        raise InvalidRepositoryStateError("retained output selection world handoff_ref disagrees with settlement")
    if transition.get("input_world") != parent_world_before:
        raise InvalidRepositoryStateError("retained output selection world input_world disagrees with settlement")
    if transition.get("parent_basis_world_oid") != handoff.parent_basis_world_oid:
        raise InvalidRepositoryStateError("retained output selection world parent basis disagrees with handoff")
    if parent_world_before not in world.parent_oids:
        raise InvalidRepositoryStateError("retained output selection world does not name parent input world")
    if handoff.output_world_oid not in world.parent_oids:
        raise InvalidRepositoryStateError("retained output selection world does not name retained output world")
    for archived in archived_retained:
        archived_handoff = archived.loaded.handoff
        if archived_handoff.output_world_oid not in world.parent_oids:
            raise InvalidRepositoryStateError("retained output selection world does not name archived output world")
    _validate_archived_handoff_refs(world.transition, archived_retained)
    _validate_handoff_head(
        handoff,
        _required_snapshot_head(world, handoff.binding, context="retained output selection"),
    )
    selected = world.operation_final.get("selected")
    if not isinstance(selected, dict) or selected.get(handoff.binding) != handoff.candidate_head:
        raise InvalidRepositoryStateError("retained output selection final record does not select handoff candidate")
    _validate_candidate_outcomes(world.operation_final, retained, archived_retained)


def _validate_archived_handoff_refs(
    transition: dict[str, object],
    archived_retained: tuple[ValidatedRetainedWorkspace, ...],
) -> None:
    raw_refs = transition.get("archived_handoff_refs")
    if not archived_retained:
        return
    expected = [archived.loaded.handoff.handoff_ref for archived in archived_retained]
    if raw_refs != expected:
        raise InvalidRepositoryStateError("retained output selection world archived handoff refs disagree")


def _snapshot_head_or_none(world: WorldCommit, binding: str) -> SubstrateHead | None:
    try:
        return world.snapshot.head_for(binding)
    except KeyError:
        return None


def _validate_candidate_outcomes(
    operation_final: dict[str, object],
    retained: ValidatedRetainedWorkspace,
    archived_retained: tuple[ValidatedRetainedWorkspace, ...],
) -> None:
    raw_outcomes = operation_final.get("candidate_outcomes")
    if not isinstance(raw_outcomes, list):
        raise InvalidRepositoryStateError("retained output selection final record is missing candidate outcomes")
    expected = {_expected_candidate_outcome_key(retained, outcome="selected")}
    expected.update(_expected_candidate_outcome_key(archived, outcome="archived") for archived in archived_retained)
    actual = {_candidate_outcome_key(raw_outcome) for raw_outcome in raw_outcomes}
    if archived_retained and actual != expected:
        raise InvalidRepositoryStateError("retained output selection final record candidate outcomes disagree")
    if not archived_retained and not expected <= actual:
        raise InvalidRepositoryStateError("retained output selection final record candidate outcomes disagree")


def _expected_candidate_outcome_key(
    retained: ValidatedRetainedWorkspace,
    *,
    outcome: str,
) -> tuple[str, str, str, str]:
    handoff = retained.loaded.handoff
    return (
        handoff.binding,
        handoff.candidate_head,
        outcome,
        handoff.candidate_id,
    )


def _candidate_outcome_key(raw_outcome: object) -> tuple[str, str, str, str]:
    if not isinstance(raw_outcome, dict):
        raise InvalidRepositoryStateError("retained output selection final record has malformed candidate outcome")
    return (
        _required_outcome_str(raw_outcome, "binding"),
        _required_outcome_str(raw_outcome, "candidate"),
        _required_outcome_str(raw_outcome, "outcome"),
        _optional_outcome_str(raw_outcome, "candidate_id", default="primary"),
    )


def _required_outcome_str(raw_outcome: dict[object, object], field: str) -> str:
    value = raw_outcome.get(field)
    if not isinstance(value, str) or not value:
        raise InvalidRepositoryStateError(
            f"retained output selection final record has malformed candidate outcome {field!r}"
        )
    return value


def _optional_outcome_str(raw_outcome: dict[object, object], field: str, *, default: str) -> str:
    value = raw_outcome.get(field, default)
    if not isinstance(value, str) or not value:
        raise InvalidRepositoryStateError(
            f"retained output selection final record has malformed candidate outcome {field!r}"
        )
    return value


def _candidate_set_operation_id(
    *,
    handoff: SealCandidateHandoff,
    settlement_ref: str,
    archived_retained: tuple[ValidatedRetainedWorkspace, ...],
) -> str:
    if not archived_retained:
        return _settlement_operation_id(handoff=handoff, settlement_ref=settlement_ref)
    digest = canonical_digest(
        {
            "schema": "vcscore/retained-candidate-set-selection-operation-id/v1",
            "selected": _candidate_set_operation_identity(handoff, outcome="selected"),
            "archived": [
                _candidate_set_operation_identity(archived.loaded.handoff, outcome="archived")
                for archived in archived_retained
            ],
            "settlement_ref": settlement_ref,
        }
    ).removeprefix("sha256:")
    return f"select_retained_set_{digest[:32]}"


def _candidate_set_operation_identity(handoff: SealCandidateHandoff, *, outcome: str) -> dict[str, str]:
    return {
        "outcome": outcome,
        "parent_ref": handoff.parent_ref,
        "handoff_ref": handoff.handoff_ref,
        "scope_ref": handoff.scope_ref,
        "scope_instance_id": handoff.scope_instance_id,
        "binding": handoff.binding,
        "candidate_id": handoff.candidate_id,
        "candidate_head": handoff.candidate_head,
        "output_world_oid": handoff.output_world_oid,
        "parent_basis_world_oid": handoff.parent_basis_world_oid,
        "store_id": handoff.store_id,
        "resource_id": handoff.resource_id,
    }


def _settlement_operation_id(*, handoff: SealCandidateHandoff, settlement_ref: str) -> str:
    digest = canonical_digest(
        {
            "schema": "vcscore/retained-output-selection-operation-id/v1",
            "parent_ref": handoff.parent_ref,
            "handoff_ref": handoff.handoff_ref,
            "scope_ref": handoff.scope_ref,
            "scope_instance_id": handoff.scope_instance_id,
            "binding": handoff.binding,
            "candidate_id": handoff.candidate_id,
            "output_world_oid": handoff.output_world_oid,
            "parent_basis_world_oid": handoff.parent_basis_world_oid,
            "settlement_ref": settlement_ref,
        }
    ).removeprefix("sha256:")
    return f"select_retained_{digest[:32]}"
