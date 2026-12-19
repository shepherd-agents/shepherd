"""Engine-free prepared task model for compiler, P-032, and g11 consumers.

Every export is immutable identity data or a pure validator/serializer.  Importing
this facade never initializes registration, storage, confinement, providers, or
execution.  Executable admission belongs to the effectful lifecycle adapter.
"""

from shepherd_dialect.workspace_control.prepared_contracts import (
    PreparedTaskContract,
    admit_prepared_declaration,
    validate_contract,
)
from shepherd_dialect.workspace_control.prepared_task_records import (
    PreparedTaskArtifact,
    PreparedTaskAttestation,
    PreparedTaskLock,
    PreparedTaskVersion,
    declaration_inputs,
    prepared_task_lock,
    procedure_digest,
    validate_artifact_envelope,
    validate_artifact_ref,
    validate_ledger,
    validate_lock,
)
from shepherd_dialect.workspace_control.prepared_types import PreparedType, matches_type, validate_type
from shepherd_dialect.workspace_control.task_records import (
    ResolvedTaskGraphRecord,
    ResolvedTaskNode,
    TaskDependencySpec,
    TaskRevisionSpec,
)
from shepherd_dialect.workspace_control.task_values import TaskValue, decode_call, encode_call

__all__ = [
    "PreparedTaskArtifact",
    "PreparedTaskAttestation",
    "PreparedTaskContract",
    "PreparedTaskLock",
    "PreparedTaskVersion",
    "PreparedType",
    "ResolvedTaskGraphRecord",
    "ResolvedTaskNode",
    "TaskDependencySpec",
    "TaskRevisionSpec",
    "TaskValue",
    "admit_prepared_declaration",
    "declaration_inputs",
    "decode_call",
    "encode_call",
    "matches_type",
    "prepared_task_lock",
    "procedure_digest",
    "validate_artifact_envelope",
    "validate_artifact_ref",
    "validate_contract",
    "validate_ledger",
    "validate_lock",
    "validate_type",
]
