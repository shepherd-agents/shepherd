"""Exact prepared record composition and cross-family refusal."""

import copy
import hashlib
import json

import pytest

from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
from shepherd_dialect.workspace_control.prepared_admin import LINUX_PROFILE, PROFILE, bounded_bytes, digest
from shepherd_dialect.workspace_control.prepared_task_records import (
    ARTIFACT_SCHEMA,
    ATTESTATION_SCHEMA,
    PreparedTaskArtifact,
    PreparedTaskAttestation,
    PreparedTaskLock,
    declaration_inputs,
    prepared_task_lock,
    procedure_digest,
)
from shepherd_dialect.workspace_control.task_records import ResolvedTaskNode, TaskRevisionSpec


def ordinary(value: int = 7) -> int:
    return value


def composition():
    """Synthetic host facts exercise records only, never native execution or storage."""
    contract = normalize_declaration(ordinary, intrinsic_policy={})
    artifact = PreparedTaskArtifact.from_json(
        {
            "schema": ARTIFACT_SCHEMA,
            "format": "python.image.v2",
            "layout": "split-runtime.v1",
            "entrypoint": {"module": "work", "qualname": "work"},
            "runtime_image": {"schema": "vcs_core.file_image.v1", "digest": "sha256:" + "a" * 64},
            "task_image": {"schema": "vcs_core.file_image.v1", "digest": "sha256:" + "b" * 64},
            "platform": {
                "os": "darwin",
                "arch": "arm64",
                "implementation": "CPython",
                "python_version": "3.12.13",
                "abi": "cpython-312-darwin",
                "system_profile": PROFILE,
            },
            "launch": {
                "interpreter": "runtime/python",
                "bootstrap": "worker/bootstrap.py",
                "import_paths": ["packages", "task"],
                "cwd": ".",
            },
            "environment": {},
        }
    )
    revision = TaskRevisionSpec(contract.digest, artifact.digest)
    attestation = PreparedTaskAttestation.from_json(
        {
            "schema": ATTESTATION_SCHEMA,
            "task_revision_digest": revision.digest,
            "source_kind": "client_submission",
            "source_identity": None,
            "produced_by_run": None,
            "derived_from": [],
            "attestor_kind": "workspace_registry",
            "attestor_id": "shepherd.workspace-control",
            "capture": {
                "artifact_digest": artifact.digest,
                "capture_profile": "submitted-image-bytes.v1",
                "source_kind": "submitted_image",
                "source_identity": None,
            },
            "preparation": {
                "declaration_inputs_digest": digest(bounded_bytes(declaration_inputs(artifact, {}))),
                "output_sha256": hashlib.sha256(b"synthetic receipt").hexdigest(),
                "procedure_digest": procedure_digest(artifact),
                "mechanism_profile": PROFILE,
                "observation": "exited_zero_and_clean",
            },
        }
    )
    node = ResolvedTaskNode("work", "v1", revision.digest, contract.digest, artifact.digest, attestation.digest)
    return prepared_task_lock(
        contract=contract, artifact=artifact, revision=revision, attestation=attestation, node=node
    )


def test_prepared_lock_validates_at_direct_construction_and_readback():
    lock = composition()
    assert PreparedTaskLock(lock.canonical_bytes) == lock
    decoded = lock.to_json()
    decoded["artifact"]["environment"]["CHANGED"] = "yes"
    assert lock.to_json()["artifact"]["environment"] == {}
    with pytest.raises(ValueError, match="cite"):
        PreparedTaskLock.from_json(decoded)


@pytest.mark.parametrize(
    ("family", "field", "value"),
    [
        ("contract", "docstring", "a different declaration"),
        ("artifact", "environment", {"MODE": "different"}),
        ("revision", "contract_digest", "sha256:" + "1" * 64),
        ("attestation", "task_revision_digest", "sha256:" + "2" * 64),
        ("node", "task_attestation_digest", "sha256:" + "3" * 64),
        ("artifact", "schema", "shepherd.task_artifact.v2"),
        ("attestation", "schema", "shepherd.task_attestation.v1"),
    ],
)
def test_changed_identity_facts_refuse(family, field, value):
    changed = composition().to_json()
    changed[family][field] = value
    with pytest.raises(ValueError, match=r"cite|epoch"):
        PreparedTaskLock.from_json(changed)


def test_typed_preparation_facts_and_client_provenance_cannot_be_promoted():
    original = composition().to_json()
    for field in ("declaration_inputs_digest", "procedure_digest"):
        changed = copy.deepcopy(original)
        changed["attestation"]["preparation"][field] = "sha256:" + "0" * 64
        with pytest.raises(ValueError, match="facts"):
            PreparedTaskLock.from_json(changed)
    changed = copy.deepcopy(original)
    changed["attestation"]["capture"]["source_identity"] = "worker asserted import"
    with pytest.raises(ValueError, match="promote"):
        PreparedTaskLock.from_json(changed)


def test_equivalent_authoring_spelling_keeps_contract_identity():
    namespace = {}
    exec("from typing import List\ndef one(value: List) -> int: pass\ndef two(value: list) -> int: pass", namespace)
    assert normalize_declaration(namespace["one"], intrinsic_policy={}) == normalize_declaration(
        namespace["two"], intrinsic_policy={}
    )


def test_environment_identity_is_preserved_without_claiming_core_admission():
    value = composition().to_json()["artifact"]
    overhead = len(json.dumps({"MODE": ""}, separators=(",", ":")).encode())
    value["environment"] = {"MODE": "x" * (65_536 - overhead)}
    artifact = PreparedTaskArtifact.from_json(value)
    assert len(artifact.canonical_bytes) > 65_536
    assert PreparedTaskArtifact(artifact.canonical_bytes) == artifact
    value["environment"]["MODE"] += "x"
    changed = PreparedTaskArtifact.from_json(value)
    assert changed.digest != artifact.digest


def test_effectful_executable_admission_owns_launch_and_environment_policy():
    from shepherd_dialect.workspace_control.prepared_retention import validate_executable_artifact

    value = composition().to_json()["artifact"]
    validate_executable_artifact(PreparedTaskArtifact.from_json(value), expected_platform=value["platform"])

    value["environment"] = {"PYTHONPATH": "host"}
    artifact = PreparedTaskArtifact.from_json(value)
    with pytest.raises(ValueError, match="reserved"):
        validate_executable_artifact(artifact)

    value["environment"] = {}
    value["launch"]["interpreter"] = "../host/python"
    artifact = PreparedTaskArtifact.from_json(value)
    with pytest.raises(ValueError, match="normalized"):
        validate_executable_artifact(artifact)

    value["launch"]["interpreter"] = "runtime/python"
    artifact = PreparedTaskArtifact.from_json(value)
    with pytest.raises(PermissionError, match="platform"):
        validate_executable_artifact(artifact, expected_platform={**value["platform"], "arch": "x86_64"})


def test_linux_platform_is_exact_and_preparation_profile_is_identity_bound():
    value = composition().to_json()["artifact"]
    mac = PreparedTaskArtifact.from_json(value)
    value["platform"] = {
        "os": "linux",
        "arch": "aarch64",
        "implementation": "CPython",
        "python_version": "3.12.13",
        "abi": "cpython-312-aarch64-linux-gnu",
        "system_profile": LINUX_PROFILE,
    }
    linux = PreparedTaskArtifact.from_json(value)
    assert linux.digest != mac.digest
    assert procedure_digest(linux) != procedure_digest(mac)
    assert declaration_inputs(linux, {})["profile"] == LINUX_PROFILE
    assert PreparedTaskArtifact(linux.canonical_bytes) == linux
    for field, replacement in (
        ("arch", "x86_64"),
        ("python_version", "3.11.16"),
        ("system_profile", PROFILE),
        ("abi", "unknown"),
    ):
        changed = copy.deepcopy(value)
        changed["platform"][field] = replacement
        with pytest.raises(ValueError, match="platform"):
            PreparedTaskArtifact.from_json(changed)
    changed = composition().to_json()
    changed["attestation"]["preparation"]["mechanism_profile"] = LINUX_PROFILE
    with pytest.raises(ValueError, match="profile"):
        PreparedTaskLock.from_json(changed)
    changed["attestation"]["schema"] = "shepherd.task_attestation.v2"
    with pytest.raises(ValueError, match="epoch"):
        PreparedTaskLock.from_json(changed)
