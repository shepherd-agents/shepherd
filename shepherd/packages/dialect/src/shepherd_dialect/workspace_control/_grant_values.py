"""Shared declaration values. Importing a grant never initializes an execution engine."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal, Protocol, Self


class TaskRepo(Protocol):
    """A repository injected into a managed Python task, limited by its admitted grant."""

    @property
    def binding(self) -> str: ...

    @property
    def authority(self) -> frozenset[str]: ...

    def read(self, path: str) -> bytes: ...

    def write(self, path: str, content: bytes, *, mode: int = 0o100644) -> Self: ...


_GRANT_DESCRIPTOR_SCHEMA = "shepherd.workspace-control.gitrepo-grant.v1"
FieldConstraint = dict[str, object]
FieldConstraintClause = tuple[FieldConstraint, ...]


@dataclass(frozen=True)
class GitRepoGrant:
    """Public GitRepo grant value for the workspace-control v0 surface.

    This is the first public spelling accepted by ``May[GitRepo, ...]``. It
    deliberately lowers to the same internal descriptor fragment as the
    existing authority slice: one GitRepo binding, optional path prefix, and an
    optional mutates equality constraint.
    """

    label: str = "GitRepoGrant"
    binding_ref: str = "workspace"
    path_prefix: str | None = None
    mutates: bool | None = None

    def __post_init__(self) -> None:
        _require_non_empty_string(self.label, "GitRepo grant label")
        _require_non_empty_string(self.binding_ref, "GitRepo grant binding_ref")
        if self.mutates is not None and not isinstance(self.mutates, bool):
            raise TypeError("GitRepo grant mutates must be a boolean or None")
        object.__setattr__(self, "path_prefix", _normalize_path_prefix(self.path_prefix))

    def to_descriptor(self, *, grant_ref: str | None = None) -> GitRepoGrantDescriptor:
        """Lower this public grant to the internal descriptor fragment."""
        ref = grant_ref or f"public:{self.label}"
        return GitRepoGrantDescriptor(
            grant_ref=ref,
            clauses=(
                GitRepoGrantClause(
                    binding_ref=self.binding_ref,
                    path_prefix=self.path_prefix,
                    mutates=self.mutates,
                ),
            ),
        )


@dataclass(frozen=True)
class GitRepoGrantClause:
    """One internal scalar GitRepo authority clause.

    ``None`` means unconstrained for that field inside the supported fragment.
    This is an internal descriptor skeleton, not public ``May[...]`` syntax.
    """

    binding_ref: str
    path_prefix: str | None = None
    mutates: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.binding_ref, str) or not self.binding_ref:
            raise ValueError("GitRepo grant clause requires a binding_ref")
        object.__setattr__(self, "path_prefix", _normalize_path_prefix(self.path_prefix))

    def to_descriptor(self) -> dict[str, object]:
        descriptor: dict[str, object] = {"binding_ref": self.binding_ref}
        if self.path_prefix is not None:
            descriptor["path_prefix"] = self.path_prefix
        if self.mutates is not None:
            descriptor["mutates"] = self.mutates
        return descriptor

    @classmethod
    def from_descriptor(cls, descriptor: Mapping[str, object]) -> GitRepoGrantClause:
        """Rehydrate one GitRepo grant clause from its stable descriptor."""
        if not isinstance(descriptor, Mapping):
            raise TypeError("GitRepo grant clause descriptor must be an object")
        allowed_fields = {"binding_ref", "path_prefix", "mutates"}
        unknown = sorted(str(key) for key in descriptor if key not in allowed_fields)
        if unknown:
            raise ValueError(f"GitRepo grant clause descriptor has unsupported field(s): {', '.join(unknown)}")
        binding_ref = descriptor.get("binding_ref")
        if not isinstance(binding_ref, str):
            raise TypeError("GitRepo grant clause descriptor binding_ref must be a string")
        path_prefix = descriptor.get("path_prefix")
        if path_prefix is not None and not isinstance(path_prefix, str):
            raise TypeError("GitRepo grant clause descriptor path_prefix must be a string or null")
        mutates = descriptor.get("mutates")
        if mutates is not None and not isinstance(mutates, bool):
            raise TypeError("GitRepo grant clause descriptor mutates must be a boolean or null")
        return cls(binding_ref=binding_ref, path_prefix=path_prefix, mutates=mutates)

    def to_constraint_clauses(self, *, route: str | None = None) -> tuple[FieldConstraintClause, ...]:
        constraints: list[FieldConstraint] = [{"field": "domain", "op": "eq", "value": "gitrepo.v0"}]
        if route is not None:
            constraints.append({"field": "route", "op": "eq", "value": route})
        constraints.append({"field": "binding_ref", "op": "eq", "value": self.binding_ref})
        if self.mutates is not None:
            constraints.append({"field": "mutates", "op": "eq", "value": self.mutates})
        if self.path_prefix is None:
            return (tuple(constraints),)
        return (
            (*constraints, {"field": "path", "op": "eq", "value": self.path_prefix}),
            (*constraints, {"field": "path", "op": "startswith", "value": f"{self.path_prefix}/"}),
        )


@dataclass(frozen=True)
class GitRepoGrantDescriptor:
    """Internal grant descriptor for the current GitRepo authority fragment."""

    grant_ref: str
    clauses: tuple[GitRepoGrantClause, ...]

    def to_descriptor(self) -> dict[str, object]:
        return {
            "schema": _GRANT_DESCRIPTOR_SCHEMA,
            "grant_ref": self.grant_ref,
            "clauses": [clause.to_descriptor() for clause in self.clauses],
        }

    @classmethod
    def from_descriptor(cls, descriptor: object) -> GitRepoGrantDescriptor:
        """Rehydrate a GitRepo grant descriptor and re-run all authority validation."""
        if not isinstance(descriptor, Mapping):
            raise TypeError("GitRepo grant descriptor must be an object")
        allowed_fields = {"schema", "grant_ref", "clauses"}
        unknown = sorted(str(key) for key in descriptor if key not in allowed_fields)
        if unknown:
            raise ValueError(f"GitRepo grant descriptor has unsupported field(s): {', '.join(unknown)}")
        if descriptor.get("schema") != _GRANT_DESCRIPTOR_SCHEMA:
            raise ValueError("GitRepo grant descriptor schema is unsupported")
        grant_ref = descriptor.get("grant_ref")
        if not isinstance(grant_ref, str) or not grant_ref:
            raise ValueError("GitRepo grant descriptor grant_ref must be a non-empty string")
        raw_clauses = descriptor.get("clauses")
        if not isinstance(raw_clauses, list | tuple):
            raise TypeError("GitRepo grant descriptor clauses must be a list")
        return cls(
            grant_ref=grant_ref,
            clauses=tuple(GitRepoGrantClause.from_descriptor(clause) for clause in raw_clauses),
        )

    @property
    def digest(self) -> str:
        return _descriptor_digest(self.to_descriptor())


def _require_non_empty_string(value: object, label: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")


def _normalize_path_prefix(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("GitRepo path_prefix must be a string or None")
    if value == "":
        raise ValueError("GitRepo path_prefix must not be empty")
    if "\0" in value:
        raise ValueError("GitRepo path_prefix must not contain NUL")
    if value == "/":
        return None
    path = PurePosixPath(value)
    if path.is_absolute():
        raise ValueError("GitRepo path_prefix must be workspace-relative")
    normalized = path.as_posix()
    if normalized in {"", "."}:
        return None
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise ValueError("GitRepo path_prefix must not escape the workspace")
    return normalized


ReadOnly = GitRepoGrant(label="ReadOnly", mutates=False)
ReadWrite = GitRepoGrant(label="ReadWrite")


def _descriptor_digest(descriptor: dict[str, object]) -> str:
    encoded = json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def grant_profile(value: object) -> Literal["readonly", "readwrite"]:
    """Decode exact recognized grant *values*, including interned Annotated metadata.

    typing can retain an equal copy of an earlier annotation. Mixing equality
    at validation with identity at lowering silently widens such a read-only grant.
    Reject subclasses and ambiguous fields before any equality comparison.
    """
    if (
        type(value) is GitRepoGrant
        and type(value.label) is str
        and type(value.binding_ref) is str
        and value.binding_ref == "workspace"
        and value.path_prefix is None
    ):
        if value.label == "ReadOnly" and value.mutates is False:
            return "readonly"
        if value.label == "ReadWrite" and value.mutates is None:
            return "readwrite"
    raise ValueError("only ReadOnly or ReadWrite repository grant metadata is supported")
