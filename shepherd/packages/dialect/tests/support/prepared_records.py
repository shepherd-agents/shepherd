"""Synthetic prepared records for portable tests; no native execution evidence."""

import hashlib
from collections.abc import Mapping
from typing import Any

from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
from shepherd_dialect.workspace_control.prepared_admin import PROFILE, bounded_bytes, digest
from shepherd_dialect.workspace_control.prepared_task_records import (
    ARTIFACT_REF_SCHEMA,
    ARTIFACT_SCHEMA,
    ATTESTATION_SCHEMA,
    PreparedTaskArtifact,
    PreparedTaskAttestation,
    PreparedTaskLock,
    PreparedTaskVersion,
    declaration_inputs,
    prepared_task_lock,
    procedure_digest,
)
from shepherd_dialect.workspace_control.task_records import ResolvedTaskNode, TaskDependencySpec, TaskRevisionSpec


def _ordinary() -> None:
    """Fix one bug in the selected workspace."""


def task_lock(
    task_id: str = "tasks.fix_bug",
    version: str = "v1",
    *,
    body: Any = _ordinary,
    may_default: str = "ReadOnly",
    declared_dependencies: Mapping[str, TaskDependencySpec] | None = None,
) -> PreparedTaskLock:
    policy = {"may_default": may_default}
    contract = normalize_declaration(body, intrinsic_policy=policy)
    artifact = PreparedTaskArtifact.from_json(
        {
            "schema": ARTIFACT_SCHEMA,
            "format": "python.image.v2",
            "layout": "split-runtime.v1",
            "entrypoint": {"module": "pkg.tasks", "qualname": "fix_bug"},
            "runtime_image": {"schema": "vcs_core.file_image.v1", "digest": "sha256:" + "a" * 64},
            "task_image": {"schema": "vcs_core.file_image.v1", "digest": digest(version.encode())},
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
    revision = TaskRevisionSpec(contract.digest, artifact.digest, declared_dependencies or {})
    attestation = PreparedTaskAttestation.from_json(
        {
            "schema": ATTESTATION_SCHEMA,
            "task_revision_digest": revision.digest,
            "source_kind": "client_submission",
            "source_identity": "world:" + "1" * 40 + ":path:pkg/tasks.py",
            "produced_by_run": "run-1",
            "derived_from": ["tasks.seed@v1"],
            "attestor_kind": "workspace_registry",
            "attestor_id": "shepherd.workspace-control",
            "capture": {
                "artifact_digest": artifact.digest,
                "capture_profile": "submitted-image-bytes.v1",
                "source_kind": "submitted_image",
                "source_identity": None,
            },
            "preparation": {
                "declaration_inputs_digest": digest(bounded_bytes(declaration_inputs(artifact, policy))),
                "output_sha256": hashlib.sha256(b"synthetic receipt").hexdigest(),
                "procedure_digest": procedure_digest(artifact),
                "mechanism_profile": PROFILE,
                "observation": "exited_zero_and_clean",
            },
        }
    )
    node = ResolvedTaskNode(task_id, version, revision.digest, contract.digest, artifact.digest, attestation.digest)
    return prepared_task_lock(
        contract=contract, artifact=artifact, revision=revision, attestation=attestation, node=node
    )


def task_version(
    task_id: str = "tasks.fix_bug",
    version: str = "v1",
    *,
    status: str = "active",
    body: Any = _ordinary,
    may_default: str = "ReadOnly",
    declared_dependencies: Mapping[str, TaskDependencySpec] | None = None,
) -> PreparedTaskVersion:
    lock = task_lock(task_id, version, body=body, may_default=may_default, declared_dependencies=declared_dependencies)
    artifact = lock.artifact.to_json()
    coordinates = {"store_id": "task-artifacts", "resource_id": "task-artifacts", "head": f"artifact-head-{version}"}
    return PreparedTaskVersion.from_json(
        {
            "lock": lock.to_json(),
            "artifact_ref": {
                "schema": ARTIFACT_REF_SCHEMA,
                "artifact_digest": lock.artifact_digest,
                "runtime_image": {**coordinates, "ref": artifact["runtime_image"]},
                "task_image": {**coordinates, "ref": artifact["task_image"]},
            },
            "base_version": None,
            "status": status,
            "metadata": {"owner": "tests"},
        }
    )
