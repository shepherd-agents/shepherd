"""Typed task artifact, revision, attestation, and resolution records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeAlias

from shepherd_dialect.workspace_control.identity_json import (
    canonical_json_bytes,
    canonical_json_digest,
    freeze_json_value,
    require_digest_citation,
    thaw_json_value,
)

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control.task_contracts import CompiledTaskContract, JsonValue

JsonObject: TypeAlias = dict[str, object]

TASK_ARTIFACT_SPEC_SCHEMA = "shepherd.task_artifact.v2"
TASK_REVISION_SPEC_SCHEMA = "shepherd.task_revision.v1"
TASK_ATTESTATION_SCHEMA = "shepherd.task_attestation.v1"
RESOLVED_TASK_GRAPH_SCHEMA = "shepherd.resolved_task_graph.v2"


def canonical_record_bytes(value: Mapping[str, object]) -> bytes:
    """Return the one canonical JSON encoding used by task identity records."""
    return canonical_json_bytes(value)


def canonical_record_digest(value: Mapping[str, object]) -> str:
    """Return a prefixed SHA-256 digest over canonical record bytes."""
    return canonical_json_digest(value)


def _require_dot_free_alias(alias: object, label: str) -> str:
    """Require one local dependency alias; ``.`` is the reserved path separator."""
    if not isinstance(alias, str) or not alias:
        raise ValueError(f"{label} aliases must be non-empty strings")
    if "." in alias:
        raise ValueError(f"{label} alias {alias!r} must not contain '.'; it is the reserved alias-path separator")
    return alias


def _require_alias_path(alias_path: object, label: str) -> str:
    """Require one flattened alias path whose dot-separated segments are valid local aliases."""
    if not isinstance(alias_path, str) or not alias_path:
        raise ValueError(f"{label} alias paths must be non-empty strings")
    for segment in alias_path.split("."):
        if not segment:
            raise ValueError(f"{label} alias path {alias_path!r} has an empty segment")
    return alias_path


@dataclass(frozen=True)
class TaskArtifactFile:
    """One normalized executable file in a task artifact."""

    path: str
    content: str
    content_digest: str
    content_encoding: str = "utf-8"
    mode: str = "100644"

    def __post_init__(self) -> None:
        parsed = PurePosixPath(self.path)
        if not self.path or parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
            raise ValueError("task artifact file path must be a normalized relative POSIX path")
        if self.path != parsed.as_posix():
            raise ValueError("task artifact file path must already be in raw normalized spelling")
        for name, value in (
            ("content", self.content),
            ("content_encoding", self.content_encoding),
            ("mode", self.mode),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"task artifact file {name} must be non-empty")
        if self.content_encoding != "utf-8":
            raise ValueError(f"unsupported task artifact content encoding: {self.content_encoding!r}")
        require_digest_citation(self.content_digest, "task artifact file content_digest")
        derived = canonical_json_digest({"path": self.path, "content": self.content})
        if self.content_digest != derived:
            raise ValueError(f"task artifact file {self.path!r} content_digest does not match its content")

    def to_json(self) -> JsonObject:
        """Return the canonical JSON-shaped file value."""
        return {
            "path": self.path,
            "content_encoding": self.content_encoding,
            "content": self.content,
            "content_digest": self.content_digest,
            "mode": self.mode,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskArtifactFile:
        """Parse one strict artifact-file value."""
        _reject_unknown(value, {"path", "content_encoding", "content", "content_digest", "mode"}, "artifact file")
        return cls(
            path=_required_str(value, "path"),
            content_encoding=_required_str(value, "content_encoding"),
            content=_required_str(value, "content"),
            content_digest=_required_str(value, "content_digest"),
            mode=_required_str(value, "mode"),
        )


@dataclass(frozen=True)
class TaskArtifactSpec:
    """Executable task bundle identity, independent of dependencies and provenance."""

    module: str
    entrypoint: str
    files: tuple[TaskArtifactFile, ...]
    requires_python: str = ">=3.11"
    format: str = "python.package.v2"
    schema: str = TASK_ARTIFACT_SPEC_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != TASK_ARTIFACT_SPEC_SCHEMA:
            raise ValueError(f"unsupported task artifact schema: {self.schema!r}")
        for name, value in (
            ("module", self.module),
            ("entrypoint", self.entrypoint),
            ("format", self.format),
            ("requires_python", self.requires_python),
        ):
            if not value:
                raise ValueError(f"task artifact {name} must be non-empty")
        if not self.files:
            raise ValueError("task artifact requires at least one file")
        if len({item.path for item in self.files}) != len(self.files):
            raise ValueError("task artifact file paths must be unique")

    def to_json(self) -> JsonObject:
        """Return canonical artifact identity fields."""
        return {
            "schema": self.schema,
            "format": self.format,
            "entrypoint": {"module": self.module, "qualname": self.entrypoint},
            "files": [item.to_json() for item in sorted(self.files, key=lambda item: item.path)],
            "requires_python": self.requires_python,
        }

    @property
    def canonical_bytes(self) -> bytes:
        """Return canonical artifact bytes."""
        return canonical_record_bytes(self.to_json())

    @property
    def digest(self) -> str:
        """Return artifact content identity."""
        return canonical_record_digest(self.to_json())

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskArtifactSpec:
        """Parse one strict artifact spec."""
        _reject_unknown(value, {"schema", "format", "entrypoint", "files", "requires_python"}, "artifact spec")
        if value.get("schema") != TASK_ARTIFACT_SPEC_SCHEMA:
            raise ValueError(f"unsupported task artifact schema: {value.get('schema')!r}")
        entrypoint = value.get("entrypoint")
        files = value.get("files")
        if not isinstance(entrypoint, Mapping):
            raise TypeError("task artifact entrypoint must be an object")
        if not isinstance(files, list) or any(not isinstance(item, Mapping) for item in files):
            raise TypeError("task artifact files must be objects")
        return cls(
            module=_required_str(entrypoint, "module"),
            entrypoint=_required_str(entrypoint, "qualname"),
            files=tuple(TaskArtifactFile.from_json(item) for item in files),
            requires_python=_required_str(value, "requires_python"),
            format=_required_str(value, "format"),
        )


@dataclass(frozen=True)
class TaskDependencySpec:
    """Author-time dependency intent retained on a task revision."""

    task_id: str
    selector: str = "active"

    def __post_init__(self) -> None:
        if not self.task_id or not self.selector:
            raise ValueError("task dependency id and selector must be non-empty")

    def to_json(self) -> JsonObject:
        """Return the declared selector value."""
        return {"task_id": self.task_id, "selector": self.selector}

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskDependencySpec:
        """Parse one declared dependency."""
        _reject_unknown(value, {"task_id", "selector"}, "task dependency")
        return cls(task_id=_required_str(value, "task_id"), selector=_required_str(value, "selector"))


@dataclass(frozen=True)
class TaskRevisionSpec:
    """Semantic task revision binding contract, artifact, and dependency intent."""

    contract_digest: str
    artifact_digest: str
    declared_dependencies: Mapping[str, TaskDependencySpec] = field(default_factory=dict)
    schema: str = TASK_REVISION_SPEC_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != TASK_REVISION_SPEC_SCHEMA:
            raise ValueError(f"unsupported task revision schema: {self.schema!r}")
        require_digest_citation(self.contract_digest, "task revision contract_digest")
        require_digest_citation(self.artifact_digest, "task revision artifact_digest")
        for alias, dependency in self.declared_dependencies.items():
            _require_dot_free_alias(alias, "task revision dependency")
            if not isinstance(dependency, TaskDependencySpec):
                raise TypeError("task revision dependencies require TaskDependencySpec values")
        object.__setattr__(self, "declared_dependencies", MappingProxyType(dict(self.declared_dependencies)))

    def to_json(self) -> JsonObject:
        """Return canonical task-revision identity fields."""
        return {
            "schema": self.schema,
            "contract_digest": self.contract_digest,
            "artifact_digest": self.artifact_digest,
            "declared_dependencies": {
                alias: self.declared_dependencies[alias].to_json() for alias in sorted(self.declared_dependencies)
            },
        }

    @property
    def digest(self) -> str:
        """Return semantic task-revision identity."""
        return canonical_record_digest(self.to_json())

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskRevisionSpec:
        """Parse one strict task revision."""
        _reject_unknown(
            value,
            {"schema", "contract_digest", "artifact_digest", "declared_dependencies"},
            "task revision",
        )
        if value.get("schema") != TASK_REVISION_SPEC_SCHEMA:
            raise ValueError(f"unsupported task revision schema: {value.get('schema')!r}")
        raw_dependencies = value.get("declared_dependencies")
        if not isinstance(raw_dependencies, Mapping):
            raise TypeError("task revision declared_dependencies must be an object")
        dependencies: dict[str, TaskDependencySpec] = {}
        for alias, raw in raw_dependencies.items():
            if not isinstance(alias, str) or not isinstance(raw, Mapping):
                raise TypeError("task revision dependencies must map strings to objects")
            dependencies[alias] = TaskDependencySpec.from_json(raw)
        return cls(
            contract_digest=_required_str(value, "contract_digest"),
            artifact_digest=_required_str(value, "artifact_digest"),
            declared_dependencies=dependencies,
        )


@dataclass(frozen=True)
class TaskAttestationRecord:
    """Raw immutable provenance evidence for one task revision."""

    task_revision_digest: str
    source_kind: str
    source_identity: str | None = None
    produced_by_run: str | None = None
    derived_from: tuple[str, ...] = ()
    attestor_kind: str = "workspace_registry"
    attestor_id: str = "shepherd.workspace-control"
    source_evidence: Mapping[str, JsonValue] = field(default_factory=dict)
    schema: str = TASK_ATTESTATION_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != TASK_ATTESTATION_SCHEMA:
            raise ValueError(f"unsupported task attestation schema: {self.schema!r}")
        require_digest_citation(self.task_revision_digest, "task attestation task_revision_digest")
        for name, value in (
            ("source_kind", self.source_kind),
            ("attestor_kind", self.attestor_kind),
            ("attestor_id", self.attestor_id),
        ):
            if not value:
                raise ValueError(f"task attestation {name} must be non-empty")
        if not isinstance(self.derived_from, (tuple, list)):
            raise TypeError("task attestation derived_from must be a sequence of strings")
        if any(not isinstance(item, str) or not item for item in self.derived_from):
            raise ValueError("task attestation derived_from values must be non-empty")
        object.__setattr__(self, "derived_from", tuple(self.derived_from))
        object.__setattr__(
            self,
            "source_evidence",
            freeze_json_value(self.source_evidence, "task attestation source_evidence"),
        )

    def to_json(self) -> JsonObject:
        """Return canonical factual attestation fields."""
        return {
            "schema": self.schema,
            "task_revision_digest": self.task_revision_digest,
            "source_kind": self.source_kind,
            "source_identity": self.source_identity,
            "produced_by_run": self.produced_by_run,
            "derived_from": list(self.derived_from),
            "attestor_kind": self.attestor_kind,
            "attestor_id": self.attestor_id,
            "source_evidence": thaw_json_value(self.source_evidence),
        }

    @property
    def digest(self) -> str:
        """Return factual provenance identity."""
        return canonical_record_digest(self.to_json())

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskAttestationRecord:
        """Parse one strict task attestation."""
        _reject_unknown(
            value,
            {
                "schema",
                "task_revision_digest",
                "source_kind",
                "source_identity",
                "produced_by_run",
                "derived_from",
                "attestor_kind",
                "attestor_id",
                "source_evidence",
            },
            "task attestation",
        )
        if value.get("schema") != TASK_ATTESTATION_SCHEMA:
            raise ValueError(f"unsupported task attestation schema: {value.get('schema')!r}")
        raw_derived = value.get("derived_from")
        raw_evidence = value.get("source_evidence")
        if not isinstance(raw_derived, list) or any(not isinstance(item, str) for item in raw_derived):
            raise TypeError("task attestation derived_from must be strings")
        if not isinstance(raw_evidence, Mapping):
            raise TypeError("task attestation source_evidence must be an object")
        return cls(
            task_revision_digest=_required_str(value, "task_revision_digest"),
            source_kind=_required_str(value, "source_kind"),
            source_identity=_optional_str(value, "source_identity"),
            produced_by_run=_optional_str(value, "produced_by_run"),
            derived_from=tuple(raw_derived),
            attestor_kind=_required_str(value, "attestor_kind"),
            attestor_id=_required_str(value, "attestor_id"),
            source_evidence=dict(raw_evidence),
        )


@dataclass(frozen=True)
class ResolvedTaskNode:
    """Exact immutable task identities selected for one run."""

    task_id: str
    version: str
    task_revision_digest: str
    contract_digest: str
    artifact_digest: str
    task_attestation_digest: str

    def __post_init__(self) -> None:
        for name, value in (("task_id", self.task_id), ("version", self.version)):
            if not value:
                raise ValueError(f"resolved task node {name} must be non-empty")
        for name, value in (
            ("task_revision_digest", self.task_revision_digest),
            ("contract_digest", self.contract_digest),
            ("artifact_digest", self.artifact_digest),
            ("task_attestation_digest", self.task_attestation_digest),
        ):
            require_digest_citation(value, f"resolved task node {name}")

    def to_json(self) -> JsonObject:
        """Return the exact selected task identities."""
        return {
            "task_id": self.task_id,
            "version": self.version,
            "task_revision_digest": self.task_revision_digest,
            "contract_digest": self.contract_digest,
            "artifact_digest": self.artifact_digest,
            "task_attestation_digest": self.task_attestation_digest,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> ResolvedTaskNode:
        """Parse one exact resolved task node."""
        fields = {
            "task_id",
            "version",
            "task_revision_digest",
            "contract_digest",
            "artifact_digest",
            "task_attestation_digest",
        }
        _reject_unknown(value, fields, "resolved task node")
        return cls(**{field_name: _required_str(value, field_name) for field_name in fields})


@dataclass(frozen=True)
class ResolvedTaskGraphRecord:
    """Canonical transitive task closure frozen before one execution."""

    root: ResolvedTaskNode
    dependencies: Mapping[str, ResolvedTaskNode] = field(default_factory=dict)
    selectors: Mapping[str, TaskDependencySpec] = field(default_factory=dict)
    schema: str = RESOLVED_TASK_GRAPH_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != RESOLVED_TASK_GRAPH_SCHEMA:
            raise ValueError(f"unsupported resolved task graph schema: {self.schema!r}")
        object.__setattr__(self, "dependencies", MappingProxyType(dict(self.dependencies)))
        object.__setattr__(self, "selectors", MappingProxyType(dict(self.selectors)))
        if set(self.dependencies) != set(self.selectors):
            raise ValueError("resolved task graph dependencies and selectors must name the same alias paths")
        for alias_path in self.dependencies:
            _require_alias_path(alias_path, "resolved task graph")
            if self.dependencies[alias_path].task_id != self.selectors[alias_path].task_id:
                raise ValueError(f"resolved task graph selector task identity disagrees at {alias_path!r}")

    def to_json(self) -> JsonObject:
        """Return the canonical exact closure."""
        return {
            "schema": self.schema,
            "root": self.root.to_json(),
            "dependencies": {alias: self.dependencies[alias].to_json() for alias in sorted(self.dependencies)},
            "selectors": {alias: self.selectors[alias].to_json() for alias in sorted(self.selectors)},
        }

    @property
    def digest(self) -> str:
        """Return the exact resolved-closure identity."""
        return canonical_record_digest(self.to_json())

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> ResolvedTaskGraphRecord:
        """Parse one strict exact closure."""
        _reject_unknown(value, {"schema", "root", "dependencies", "selectors"}, "resolved task graph")
        if value.get("schema") != RESOLVED_TASK_GRAPH_SCHEMA:
            raise ValueError(f"unsupported resolved task graph schema: {value.get('schema')!r}")
        root = value.get("root")
        dependencies = value.get("dependencies")
        selectors = value.get("selectors")
        if not isinstance(root, Mapping):
            raise TypeError("resolved task graph root must be an object")
        if not isinstance(dependencies, Mapping) or not isinstance(selectors, Mapping):
            raise TypeError("resolved task graph dependencies/selectors must be objects")
        parsed_dependencies: dict[str, ResolvedTaskNode] = {}
        parsed_selectors: dict[str, TaskDependencySpec] = {}
        for alias, raw in dependencies.items():
            if not isinstance(alias, str) or not isinstance(raw, Mapping):
                raise TypeError("resolved task graph dependencies must map strings to objects")
            parsed_dependencies[alias] = ResolvedTaskNode.from_json(raw)
        for alias, raw in selectors.items():
            if not isinstance(alias, str) or not isinstance(raw, Mapping):
                raise TypeError("resolved task graph selectors must map strings to objects")
            parsed_selectors[alias] = TaskDependencySpec.from_json(raw)
        return cls(
            root=ResolvedTaskNode.from_json(root),
            dependencies=parsed_dependencies,
            selectors=parsed_selectors,
        )


def verify_task_records(
    *,
    contract: CompiledTaskContract,
    artifact: TaskArtifactSpec,
    revision: TaskRevisionSpec,
    attestation: TaskAttestationRecord,
) -> None:
    """Cross-validate one contract/artifact/revision/attestation composition.

    This is the registration-side half of the Milestone-H verified constructor:
    every cross-layer citation must hold before a composition is persisted or
    becomes executable. Artifact file content digests are already verified by
    ``TaskArtifactFile`` itself.
    """
    from shepherd_dialect.workspace_control.task_contracts import CompiledTaskContract as _Contract

    if not isinstance(contract, _Contract):
        raise TypeError("verify_task_records requires a CompiledTaskContract")
    for name, record, expected_type in (
        ("artifact", artifact, TaskArtifactSpec),
        ("revision", revision, TaskRevisionSpec),
        ("attestation", attestation, TaskAttestationRecord),
    ):
        if not isinstance(record, expected_type):
            raise TypeError(f"verify_task_records requires a {expected_type.__name__} for {name}")
    if revision.contract_digest != contract.digest:
        raise ValueError("task revision contract_digest does not cite the supplied contract")
    if revision.artifact_digest != artifact.digest:
        raise ValueError("task revision artifact_digest does not cite the supplied artifact")
    if attestation.task_revision_digest != revision.digest:
        raise ValueError("task attestation does not cite the supplied task revision")
    if (contract.module, contract.entrypoint) != (artifact.module, artifact.entrypoint):
        raise ValueError("task contract and task artifact must name one module entrypoint binding")


def _required_str(value: Mapping[str, object], field_name: str) -> str:
    raw = value.get(field_name)
    if not isinstance(raw, str) or not raw:
        raise TypeError(f"{field_name} must be a non-empty string")
    return raw


def _optional_str(value: Mapping[str, object], field_name: str) -> str | None:
    raw = value.get(field_name)
    if raw is not None and (not isinstance(raw, str) or not raw):
        raise TypeError(f"{field_name} must be a non-empty string or null")
    return raw


def _reject_unknown(value: Mapping[str, object], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{label} has unsupported field(s): {', '.join(unknown)}")


__all__ = [
    "RESOLVED_TASK_GRAPH_SCHEMA",
    "TASK_ARTIFACT_SPEC_SCHEMA",
    "TASK_ATTESTATION_SCHEMA",
    "TASK_REVISION_SPEC_SCHEMA",
    "ResolvedTaskGraphRecord",
    "ResolvedTaskNode",
    "TaskArtifactFile",
    "TaskArtifactSpec",
    "TaskAttestationRecord",
    "TaskDependencySpec",
    "TaskRevisionSpec",
    "canonical_record_bytes",
    "canonical_record_digest",
    "verify_task_records",
]
