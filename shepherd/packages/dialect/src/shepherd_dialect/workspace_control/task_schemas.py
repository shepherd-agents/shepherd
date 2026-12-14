"""Task-artifact identity records shared by workspace-control schemas."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

JsonObject = dict[str, object]


@dataclass(frozen=True)
class TaskArtifactRef:
    """Structured citation to one immutable task artifact revision."""

    binding: str
    store_id: str
    resource_id: str
    head: str
    artifact_digest: str
    schema: str = "shepherd.workspace_control.task_artifact_ref.v1"

    def __post_init__(self) -> None:
        _require_non_empty_str(self.schema, "task_artifact_ref.schema")
        for field_name, value in (
            ("binding", self.binding),
            ("store_id", self.store_id),
            ("resource_id", self.resource_id),
            ("head", self.head),
            ("artifact_digest", self.artifact_digest),
        ):
            _require_non_empty_str(value, f"task_artifact_ref.{field_name}")

    def to_json(self) -> JsonObject:
        return {
            "schema": self.schema,
            "binding": self.binding,
            "store_id": self.store_id,
            "resource_id": self.resource_id,
            "head": self.head,
            "artifact_digest": self.artifact_digest,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskArtifactRef:
        return cls(
            schema=_required_str(value, "schema"),
            binding=_required_str(value, "binding"),
            store_id=_required_str(value, "store_id"),
            resource_id=_required_str(value, "resource_id"),
            head=_required_str(value, "head"),
            artifact_digest=_required_str(value, "artifact_digest"),
        )


def _required_str(value: Mapping[str, object], field_name: str) -> str:
    raw = value.get(field_name)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{field_name} must be a non-empty string")
    return raw


def _require_non_empty_str(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty string")


__all__ = ["TaskArtifactRef"]
