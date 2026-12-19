"""Effectful-side validation of core-owned prepared artifact retrieval records."""

from __future__ import annotations

from typing import Any, cast

from vcs_core.runtime_api import (
    StoredFileImage,
    validate_preparation_environment,
    validate_preparation_launch,
)

from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, record
from shepherd_dialect.workspace_control.prepared_task_records import (
    WRITER_NAME,
    PreparedTaskArtifact,
    validate_artifact_ref,
    validate_ledger,
)


def validate_executable_artifact(artifact: PreparedTaskArtifact, *, expected_platform: object | None = None) -> None:
    """Apply core-owned launch/environment policy before an artifact can be used."""
    if type(artifact) is not PreparedTaskArtifact:
        raise ValueError("executable admission requires a prepared artifact")
    data = artifact.to_json()
    if data["layout"] != "split-runtime.v1":
        raise ValueError("unsupported prepared launch layout")
    launch = record(data["launch"])
    validate_preparation_launch(
        cast("str", launch["interpreter"]),
        cast("str", launch["bootstrap"]),
        tuple(cast("list[str]", array(launch["import_paths"]))),
        cast("str", launch["cwd"]),
    )
    validate_preparation_environment(data["environment"])
    if expected_platform is not None and data["platform"] != expected_platform:
        raise PermissionError("prepared artifact platform differs from the execution host")


def validate_retained_artifact_ref(value: object, artifact: PreparedTaskArtifact) -> None:
    """Validate inert composition and then core-owned stored coordinates."""
    validate_artifact_ref(value, artifact)
    data = record(value)
    images = [StoredFileImage.from_json(record(data[key])) for key in ("runtime_image", "task_image")]
    if (images[0].store_id, images[0].resource_id, images[0].head) != (
        images[1].store_id,
        images[1].resource_id,
        images[1].head,
    ):
        raise ValueError("artifact components must cite the same retained candidate")


def validate_retained_ledger(value: object) -> dict[str, Any]:
    """Validate pure ledger meaning plus every core-owned retrieval coordinate."""
    data = validate_ledger(value)
    for versions in record(data["tasks"]).values():
        for raw in array(versions):
            item = record(raw)
            lock = record(item["lock"])
            if lock["kind"] == "agent":
                if record(lock["node"])["task_id"] == WRITER_NAME:
                    from shepherd_dialect.workspace_control.agent_spec import writer_spec

                    if (
                        record(lock["node"])["version"] != "v1"
                        or item["status"] != "active"
                        or item["base_version"] is not None
                        or record(lock["revision"])["declared_dependencies"]
                        or record(lock["validation"])["derived_from"]
                        or writer_spec().contract.canonical_bytes != canonical_bytes(lock["contract"])
                    ):
                        raise ValueError("reserved declaration differs from the built-in writer")
                continue
            validate_retained_artifact_ref(item["artifact_ref"], PreparedTaskArtifact.from_json(lock["artifact"]))
    return data


__all__ = [
    "validate_executable_artifact",
    "validate_retained_artifact_ref",
    "validate_retained_ledger",
]
