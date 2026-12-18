"""Internal runtime handle and ambient-context types."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from vcs_core._workspace_files import WorkspaceFileInput
    from vcs_core.types import ScopeInfo


@dataclass(frozen=True)
class SealRequest:
    """Execution-only ownership marker, distinct from caller-provided JSON."""

    owner: str
    parent: str

    checkout: WorkspaceFileInput | None = None
    evidence: Callable[[], dict[str, object]] | None = None

    def to_metadata(self, creation: str) -> dict[str, object]:
        result: dict[str, object] = {"owner": self.owner, "parent": self.parent, "creation": creation}
        if self.checkout is not None:
            from vcs_core._regular_file import digest
            from vcs_core._workspace_checkout import CheckoutRequirement

            if self.checkout.permissions is None or self.checkout.local is None:
                raise ValueError("Missing local checkout permissions or bytes")
            result["checkout"] = CheckoutRequirement(
                self.checkout.path, digest(self.checkout.local), self.checkout.permissions, self.checkout.attachment_id
            ).to_json()
        return result


@dataclass(frozen=True)
class SealEvidence:
    """Detached JSON for the operation completion, available before starting the seal."""

    payload: dict[str, object]

    @classmethod
    def capture(cls, value: object) -> SealEvidence:
        from vcs_core._world_types import compact_json_bytes

        if not isinstance(value, dict) or not value:
            raise ValueError("Expected a nonempty seal evidence object.")
        data = compact_json_bytes(value)
        if len(data) > 256 * 1024:
            raise ValueError("Seal evidence exceeds 256 KiB.")
        payload = json.loads(data)
        if payload != value:
            raise ValueError("Seal evidence must round-trip as JSON.")
        return cls(payload)


@dataclass(frozen=True)
class OperationRefInfo:
    """Internal live handle for one in-flight operation ref."""

    handle_id: str
    kind: str
    ref: str
    scope_ref: str
    scope_instance_id: str
    parent_op_ref: str | None
    base_oid: str
    session_id: str | None = None
    operation_id: str | None = None
    parent_operation_id: str | None = None
    operation_label: str | None = None
    world_id: str | None = None
    world_disposition: str | None = None
    nested_parent_scope_ref: str | None = None
    nested_child_scope_ref: str | None = None
    nested_ancestry_chain: tuple[str, ...] = ()

    @property
    def durable_id(self) -> str:
        """Return the durable operation identity for this handle."""
        return self.operation_id or self.handle_id

    @property
    def display_label(self) -> str:
        """Return the best available human-readable label for this handle."""
        return self.operation_label or self.durable_id


@dataclass(frozen=True)
class ExecutionContext:
    """Explicit domain identity for one runtime execution boundary."""

    scope_ref: str
    scope_name: str
    scope_instance_id: str
    world_id: str
    session_id: str | None = None
    parent_operation_id: str | None = None

    @classmethod
    def from_scope(
        cls,
        scope: ScopeInfo,
        *,
        session_id: str | None = None,
        parent_operation_id: str | None = None,
    ) -> ExecutionContext:
        if scope.world_id is None:
            raise RuntimeError(f"Scope {scope.ref!r} is missing durable world_id.")
        return cls(
            scope_ref=scope.ref,
            scope_name=scope.name,
            scope_instance_id=scope.instance_id,
            world_id=scope.world_id,
            session_id=session_id,
            parent_operation_id=parent_operation_id,
        )

    def matches_scope(self, scope: ScopeInfo) -> bool:
        return self.scope_ref == scope.ref and self.scope_instance_id == scope.instance_id


@dataclass(frozen=True)
class RuntimeContext:
    """Framework-owned ambient runtime context."""

    world: ScopeInfo | None = None
    execution: ExecutionContext | None = None
    operation_stack: tuple[OperationRefInfo, ...] = ()

    @property
    def span(self) -> OperationRefInfo | None:
        if not self.operation_stack:
            return None
        return self.operation_stack[-1]
