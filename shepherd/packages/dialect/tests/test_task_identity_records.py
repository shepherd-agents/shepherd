"""Golden behavior for the five-layer task identity model."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from shepherd_dialect.workspace_control.task_contracts import compile_task_contract_from_source
from shepherd_dialect.workspace_control.task_records import (
    ResolvedTaskGraphRecord,
    ResolvedTaskNode,
    TaskArtifactFile,
    TaskArtifactSpec,
    TaskAttestationRecord,
    TaskDependencySpec,
    TaskRevisionSpec,
    canonical_record_digest,
)


def _records(*, source_identity: str = "world:w1:path:tasks.py") -> tuple[object, ...]:
    source = "from shepherd import GitRepo\ndef work(repo: GitRepo) -> str:\n 'Repair.'\n"
    contract = compile_task_contract_from_source(module_name="tasks", qualname="work", source_text=source)
    content_digest = canonical_record_digest({"path": "tasks.py", "content": source})
    artifact = TaskArtifactSpec(
        module="tasks",
        entrypoint="work",
        files=(TaskArtifactFile(path="tasks.py", content=source, content_digest=content_digest),),
    )
    revision = TaskRevisionSpec(
        contract_digest=contract.digest,
        artifact_digest=artifact.digest,
        declared_dependencies={"helper": TaskDependencySpec(task_id="helpers.fix")},
    )
    attestation = TaskAttestationRecord(
        task_revision_digest=revision.digest,
        source_kind="workspace_source",
        source_identity=source_identity,
        produced_by_run="run-1",
        derived_from=("run-1",),
    )
    node = ResolvedTaskNode(
        task_id="tasks.work",
        version="v1",
        task_revision_digest=revision.digest,
        contract_digest=contract.digest,
        artifact_digest=artifact.digest,
        task_attestation_digest=attestation.digest,
    )
    graph = ResolvedTaskGraphRecord(root=node)
    return contract, artifact, revision, attestation, graph


def test_five_identity_layers_are_independently_addressed() -> None:
    contract, artifact, revision, attestation, graph = _records()
    digests = {contract.digest, artifact.digest, revision.digest, attestation.digest, graph.digest}
    assert len(digests) == 5
    assert all(digest.startswith("sha256:") for digest in digests)


def test_equal_content_different_provenance_changes_attestation_and_graph_only() -> None:
    first = _records(source_identity="world:w1:path:tasks.py")
    second = _records(source_identity="world:w2:path:tasks.py")
    assert [item.digest for item in first[:3]] == [item.digest for item in second[:3]]
    assert first[3].digest != second[3].digest
    assert first[4].digest != second[4].digest


def test_dependency_intent_changes_revision_but_not_contract_or_artifact() -> None:
    contract, artifact, revision, _, _ = _records()
    changed = TaskRevisionSpec(
        contract_digest=contract.digest,
        artifact_digest=artifact.digest,
        declared_dependencies={"helper": TaskDependencySpec(task_id="helpers.fix", selector="v2")},
    )
    assert changed.digest != revision.digest
    assert changed.contract_digest == contract.digest
    assert changed.artifact_digest == artifact.digest


def test_exact_resolution_changes_graph_without_changing_selector_intent() -> None:
    _, _, revision, attestation, graph = _records()
    dependency = ResolvedTaskNode(
        task_id="helpers.fix",
        version="v1",
        task_revision_digest=canonical_record_digest({"fixture": "dep-v1"}),
        contract_digest=canonical_record_digest({"fixture": "contract-dep"}),
        artifact_digest=canonical_record_digest({"fixture": "artifact-dep"}),
        task_attestation_digest=canonical_record_digest({"fixture": "attestation-dep"}),
    )
    first = ResolvedTaskGraphRecord(
        root=graph.root,
        dependencies={"helper": dependency},
        selectors={"helper": TaskDependencySpec(task_id="helpers.fix")},
    )
    second = ResolvedTaskGraphRecord(
        root=graph.root,
        dependencies={
            "helper": replace(
                dependency,
                version="v2",
                task_revision_digest=canonical_record_digest({"fixture": "dep-v2"}),
            )
        },
        selectors={"helper": TaskDependencySpec(task_id="helpers.fix")},
    )
    assert revision.digest == attestation.task_revision_digest
    assert first.selectors == second.selectors
    assert first.digest != second.digest


@pytest.mark.parametrize("index", range(1, 5))
def test_record_families_round_trip_strictly(index: int) -> None:
    values = _records()[1:]
    value = values[index - 1]
    restored = type(value).from_json(json.loads(json.dumps(value.to_json())))
    assert restored == value
    payload = value.to_json()
    payload["unknown"] = True
    with pytest.raises(ValueError, match="unsupported field"):
        type(value).from_json(payload)


def test_attestation_is_raw_evidence_not_p032_policy() -> None:
    attestation = _records()[3]
    payload = attestation.to_json()
    assert not ({"trust_class", "posture", "placement", "executor_policy"} & set(payload))


@pytest.mark.parametrize("origins", ["run-1", b"run-1", {"run-1": True}, [1], [""]])
def test_attestation_refuses_non_sequence_or_non_string_origins(origins: object) -> None:
    """Direct construction enforces the same origin shape as persisted readback."""
    with pytest.raises((TypeError, ValueError), match="derived_from"):
        replace(_records()[3], derived_from=origins)


def test_graph_readback_refuses_selector_node_identity_mismatch() -> None:
    """Persistence cannot reintroduce a selector for a different task at an existing edge."""
    graph = _records()[4]
    payload = graph.to_json()
    payload["dependencies"] = {"child": graph.root.to_json()}
    payload["selectors"] = {"child": TaskDependencySpec(task_id="different.task").to_json()}
    with pytest.raises(ValueError, match="selector task identity"):
        ResolvedTaskGraphRecord.from_json(payload)
