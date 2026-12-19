# under-test: vcs_core._world_operation_protocol
"""Refusal controls for validation reuse within one operation journal read."""

from copy import deepcopy

import pytest
from vcs_core import WORLD_TRANSITION_SCHEMA, InvalidRepositoryStateError, WorldSnapshot
from vcs_core._world_operation_protocol import _OperationPayloadValidation, validate_operation_status_fields
from vcs_core.testing import OperationFinalBuilder


def _finalized_payload():
    prepared = OperationFinalBuilder("op").build_prepared(
        operation_kind="bootstrap",
        target_ref="refs/worlds/ground",
        input_world_oid=None,
        snapshot=WorldSnapshot(()),
        transition={"schema": WORLD_TRANSITION_SCHEMA, "operation_id": "op", "parent_worlds": [], "flag": False},
    )
    finalized = prepared.finalize()
    return {
        "status": "finalized",
        "operation_id": prepared.operation_id,
        "operation_kind": prepared.operation_kind,
        "target_ref": prepared.target_ref,
        "input_world_oid": prepared.input_world_oid,
        "prepared_world_operation": prepared.to_json(),
        "prepared_world_operation_digest": prepared.prepared_operation_digest(),
        "snapshot": finalized.snapshot.to_json(),
        "snapshot_digest": finalized.snapshot_digest,
        "transition": dict(finalized.transition),
        "parents": list(finalized.parents),
        "operation_final": dict(finalized.operation_final.payload),
        "operation_final_digest": finalized.operation_final_digest,
        "selected": dict(finalized.selected),
        "candidate_refs": [],
        "candidate_commits": [],
        "candidate_outcomes": [],
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operation_id", "other"),
        ("operation_kind", "other"),
        ("target_ref", "refs/worlds/other"),
        ("input_world_oid", "a" * 40),
        ("prepared_world_operation", {}),
        ("prepared_world_operation_digest", "sha256:" + "0" * 64),
        ("snapshot", {"heads": [{}]}),
        ("snapshot_digest", "sha256:" + "0" * 64),
        ("transition", {}),
        ("parents", ["a" * 40]),
        ("operation_final", {}),
        ("operation_final_digest", "sha256:" + "0" * 64),
        ("selected", {"workspace": "a" * 40}),
        ("candidate_refs", [{}]),
        ("candidate_commits", [{}]),
        ("candidate_outcomes", [{}]),
        ("status", "unsupported"),
        ("publication_plan", {}),
    ],
)
def test_changed_record_or_correlation_is_revalidated_after_success(field, value):
    original = _finalized_payload()
    validation = _OperationPayloadValidation()
    validate_operation_status_fields(original, validation=validation)
    altered = deepcopy(original)
    altered[field] = value
    with pytest.raises(InvalidRepositoryStateError):
        validate_operation_status_fields(altered, validation=validation)
    # A failed validation must neither poison the original nor bless a repeated failure.
    validate_operation_status_fields(deepcopy(original), validation=validation)
    with pytest.raises(InvalidRepositoryStateError):
        validate_operation_status_fields(altered, validation=validation)


def test_missing_nullable_correlation_is_not_equal_to_explicit_null():
    payload = _finalized_payload()
    validation = _OperationPayloadValidation()
    validate_operation_status_fields(payload, validation=validation)
    del payload["input_world_oid"]
    with pytest.raises(InvalidRepositoryStateError, match="input_world_oid is required"):
        validate_operation_status_fields(payload, validation=validation)


def test_equal_python_values_with_different_canonical_bytes_are_revalidated():
    original = _finalized_payload()
    payload = deepcopy(original)
    validation = _OperationPayloadValidation()
    validate_operation_status_fields(original, validation=validation)
    payload["prepared_world_operation"]["transition"]["flag"] = 0
    assert payload == original  # Python equates False and 0; the recorded digest does not.
    with pytest.raises(InvalidRepositoryStateError, match="digest"):
        validate_operation_status_fields(payload, validation=validation)


def test_identical_finalized_records_still_require_each_status_fields():
    payload = _finalized_payload()
    validation = _OperationPayloadValidation()
    validate_operation_status_fields(payload, validation=validation)
    payload["status"] = "world_committed"
    with pytest.raises(InvalidRepositoryStateError, match="world_oid is required"):
        validate_operation_status_fields(payload, validation=validation)
    payload["world_oid"] = "a" * 40
    validate_operation_status_fields(payload, validation=validation)
    payload["status"] = "failed"
    with pytest.raises(InvalidRepositoryStateError, match="error is required"):
        validate_operation_status_fields(payload, validation=validation)
