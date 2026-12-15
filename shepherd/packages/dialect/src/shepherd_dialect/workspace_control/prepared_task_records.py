"""Pure prepared task identity, composition, and inert storage citations.

These records describe canonical task identity.  They neither inspect retained
bytes nor establish launch policy, custody, host compatibility, or execution
authority.  Effectful adapters must establish those facts before use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, fields, record
from shepherd_dialect.workspace_control.identity_json import require_digest_citation
from shepherd_dialect.workspace_control.prepared_admin import (
    LINUX_PROFILE,
    PROFILE,
    PROFILES,
    bounded_bytes,
    dependencies,
    digest,
    entrypoint,
    provenance,
    read_record,
    task_id,
    text,
)
from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract
from shepherd_dialect.workspace_control.task_records import ResolvedTaskNode, TaskDependencySpec, TaskRevisionSpec

ARTIFACT_SCHEMA = "shepherd.task_artifact.v4"
ATTESTATION_SCHEMA = "shepherd.task_attestation.v3"
ARTIFACT_ENVELOPE_SCHEMA = "shepherd.workspace_control.task_artifact.v3"
LEDGER_SCHEMA = "shepherd.workspace_control.tasks.v5"
ARTIFACT_REF_SCHEMA = "shepherd.workspace_control.task_artifact_ref.v2"
LOCK_SCHEMA = "shepherd.prepared_task_lock.v2"
IMAGE_SCHEMA = "vcs_core.file_image.v1"
RECORD_BYTES = 262_144


def validate_image_citation(value: object) -> None:
    """Validate only the exact inert image citation carried by task identity."""
    data = record(value)
    fields(data, {"schema", "digest"})
    if data["schema"] != IMAGE_SCHEMA:
        raise ValueError("unsupported file image citation schema")
    require_digest_citation(data["digest"], "file image citation digest")


def validate_prepared_platform(value: object) -> None:
    """Validate the two explicit runtime identities without inspecting a host."""
    data = record(value)
    common = {"implementation": "CPython"}
    supported = (
        {
            **common,
            "os": "darwin",
            "arch": "arm64",
            "python_version": "3.12.13",
            "abi": "cpython-312-darwin",
            "system_profile": PROFILE,
        },
        {
            **common,
            "os": "linux",
            "arch": "aarch64",
            "python_version": "3.12.13",
            "abi": "cpython-312-aarch64-linux-gnu",
            "system_profile": LINUX_PROFILE,
        },
    )
    if not any(data == profile for profile in supported):
        raise ValueError("unsupported prepared artifact platform")


def _validate_launch_identity(value: object) -> None:
    launch = record(value)
    fields(launch, {"interpreter", "bootstrap", "import_paths", "cwd"})
    if any(type(launch[key]) is not str for key in ("interpreter", "bootstrap", "cwd")):
        raise ValueError("prepared launch identity requires exact strings")
    paths = array(launch["import_paths"])
    if any(type(path) is not str for path in paths):
        raise ValueError("prepared launch identity requires an ordered string list")


def _validate_environment_identity(value: object) -> None:
    environment = record(value)
    if any(type(key) is not str or type(item) is not str for key, item in environment.items()):
        raise ValueError("prepared environment identity requires an exact string map")


@dataclass(frozen=True)
class PreparedTaskArtifact:
    """Captured execution identity; executable admissibility is a separate claim."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        data = read_record(self.canonical_bytes, RECORD_BYTES)
        fields(
            data,
            {
                "schema",
                "format",
                "layout",
                "entrypoint",
                "runtime_image",
                "task_image",
                "platform",
                "launch",
                "environment",
            },
        )
        if (data["schema"], data["format"], data["layout"]) != (ARTIFACT_SCHEMA, "python.image.v2", "split-runtime.v1"):
            raise ValueError("unsupported prepared artifact epoch/format")
        entrypoint(data["entrypoint"])
        validate_image_citation(data["runtime_image"])
        validate_image_citation(data["task_image"])
        platform = record(data["platform"])
        fields(platform, {"os", "arch", "implementation", "python_version", "abi", "system_profile"})
        validate_prepared_platform(platform)
        _validate_launch_identity(data["launch"])
        _validate_environment_identity(data["environment"])

    @classmethod
    def from_json(cls, value: object) -> PreparedTaskArtifact:
        return cls(bounded_bytes(value, RECORD_BYTES))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, RECORD_BYTES)

    @property
    def digest(self) -> str:
        return digest(self.canonical_bytes)


def declaration_inputs(artifact: PreparedTaskArtifact, intrinsic_policy: object) -> dict[str, object]:
    """Project semantic declaration inputs without attempts, deadlines or paths."""
    return {
        "artifact_digest": artifact.digest,
        "entrypoint": artifact.to_json()["entrypoint"],
        "contract_schema": "shepherd.task_contract.v4",
        "value_schema": "shepherd.task_value.v1",
        "profile": artifact.to_json()["platform"]["system_profile"],
        "intrinsic_policy": intrinsic_policy,
    }


def procedure_digest(artifact: PreparedTaskArtifact) -> str:
    """Bind the complete runtime image and its fixed ordered launch declaration."""
    data = artifact.to_json()
    return digest(
        canonical_bytes(
            {
                "runtime_image": data["runtime_image"],
                "launch": data["launch"],
                "profile": data["platform"]["system_profile"],
            }
        )
    )


@dataclass(frozen=True)
class PreparedTaskAttestation:
    """Typed host observations with client provenance explicitly separated."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        data = read_record(self.canonical_bytes, RECORD_BYTES)
        fields(
            data,
            {
                "schema",
                "task_revision_digest",
                "source_kind",
                "source_identity",
                "produced_by_run",
                "derived_from",
                "attestor_kind",
                "attestor_id",
                "capture",
                "preparation",
            },
        )
        if data["schema"] != ATTESTATION_SCHEMA:
            raise ValueError("unsupported prepared attestation epoch")
        require_digest_citation(data["task_revision_digest"], "prepared task revision")
        array(data["derived_from"])
        provenance({key: data[key] for key in ("source_identity", "produced_by_run", "derived_from")})
        if (data["source_kind"], data["attestor_kind"], data["attestor_id"]) != (
            "client_submission",
            "workspace_registry",
            "shepherd.workspace-control",
        ):
            raise ValueError("unsupported prepared provenance producer")
        capture = record(data["capture"])
        fields(capture, {"artifact_digest", "capture_profile", "source_kind", "source_identity"})
        require_digest_citation(capture["artifact_digest"], "captured artifact")
        if (capture["capture_profile"], capture["source_kind"], capture["source_identity"]) != (
            "submitted-image-bytes.v1",
            "submitted_image",
            None,
        ):
            raise ValueError("capture cannot promote client provenance into host observations")
        preparation = record(data["preparation"])
        fields(
            preparation,
            {"declaration_inputs_digest", "output_sha256", "procedure_digest", "mechanism_profile", "observation"},
        )
        for key in ("declaration_inputs_digest", "procedure_digest"):
            require_digest_citation(preparation[key], f"prepared {key}")
        if (
            type(preparation["output_sha256"]) is not str
            or re.fullmatch(r"[0-9a-f]{64}", preparation["output_sha256"]) is None
        ):
            raise ValueError("prepared output requires an exact SHA-256")
        if preparation["mechanism_profile"] not in PROFILES or preparation["observation"] != "exited_zero_and_clean":
            raise ValueError("attestation requires observed clean zero exit")

    @classmethod
    def from_json(cls, value: object) -> PreparedTaskAttestation:
        return cls(bounded_bytes(value, RECORD_BYTES))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, RECORD_BYTES)

    @property
    def digest(self) -> str:
        return digest(self.canonical_bytes)


WRITER_NAME = "_shepherd_propose"


def declaration_record(
    *,
    name: str,
    version: str,
    contract: PreparedTaskContract,
    declared_dependencies: dict[str, Any],
    derived_from: list[str],
) -> dict[str, Any]:
    """Construct the only valid non-executable composition from immutable inputs."""
    from shepherd_dialect.workspace_control.agent_contract import AGENT_SCHEMA, validate_agent_contract

    validate_agent_contract(name, contract)
    dependencies(declared_dependencies)
    provenance({"produced_by_run": None, "derived_from": derived_from, "source_identity": None})
    implementation = digest(canonical_bytes({"schema": AGENT_SCHEMA, "name": name, "contract": contract.to_json()}))
    revision = TaskRevisionSpec(
        contract.digest,
        implementation,
        {alias: TaskDependencySpec(**value) for alias, value in declared_dependencies.items()},
    )
    validation = {
        "schema": "shepherd.agent_validation.v1",
        "task_revision_digest": revision.digest,
        "observation": "validated_contract",
        "derived_from": derived_from,
    }
    node = ResolvedTaskNode(
        name, version, revision.digest, contract.digest, implementation, digest(bounded_bytes(validation))
    )
    return {
        "schema": LOCK_SCHEMA,
        "kind": "agent",
        "contract": contract.to_json(),
        "revision": revision.to_json(),
        "validation": validation,
        "node": node.to_json(),
    }


def _validate_declaration(data: dict[str, Any]) -> None:
    fields(data, {"schema", "kind", "contract", "revision", "validation", "node"})
    node = record(data["node"])
    validation = record(data["validation"])
    expected = declaration_record(
        name=task_id(node.get("task_id")),
        version=text(node.get("version")),
        contract=PreparedTaskContract.from_json(data["contract"]),
        declared_dependencies=record(record(data["revision"]).get("declared_dependencies")),
        derived_from=[text(parent) for parent in array(validation.get("derived_from"))],
    )
    if bounded_bytes(expected) != bounded_bytes(data):
        raise ValueError("agent lock disagrees with its declaration or validation evidence")


def validate_lock(value: object) -> None:
    """Validate every prepared identity family and cross-record citation together."""
    data = record(value)
    if data.get("kind") == "agent":
        _validate_declaration(data)
        return
    fields(data, {"schema", "kind", "contract", "artifact", "revision", "attestation", "node"})
    if data["schema"] != LOCK_SCHEMA or data["kind"] != "python":
        raise ValueError("unsupported prepared task lock epoch")
    contract = PreparedTaskContract.from_json(data["contract"])
    artifact = PreparedTaskArtifact.from_json(data["artifact"])
    attestation = PreparedTaskAttestation.from_json(data["attestation"])
    revision_data = record(data["revision"])
    fields(revision_data, {"schema", "contract_digest", "artifact_digest", "declared_dependencies"})
    dependencies(revision_data["declared_dependencies"])
    revision = TaskRevisionSpec.from_json(revision_data)
    node_data = record(data["node"])
    fields(
        node_data,
        {"task_id", "version", "task_revision_digest", "contract_digest", "artifact_digest", "task_attestation_digest"},
    )
    if task_id(node_data["task_id"]) == WRITER_NAME:
        raise ValueError("the workspace writer name is reserved")
    text(node_data["version"])
    node = ResolvedTaskNode.from_json(node_data)
    facts = attestation.to_json()
    if facts["preparation"]["mechanism_profile"] != artifact.to_json()["platform"]["system_profile"]:
        raise ValueError("preparation profile differs from the recorded artifact")
    if revision.contract_digest != contract.digest or revision.artifact_digest != artifact.digest:
        raise ValueError("revision does not cite the supplied prepared contract/artifact")
    if facts["task_revision_digest"] != revision.digest or facts["capture"]["artifact_digest"] != artifact.digest:
        raise ValueError("attestation does not cite the supplied revision/artifact")
    if facts["preparation"]["declaration_inputs_digest"] != digest(
        canonical_bytes(declaration_inputs(artifact, contract.to_json()["intrinsic_policy"]))
    ) or facts["preparation"]["procedure_digest"] != procedure_digest(artifact):
        raise ValueError("preparation facts disagree with declaration inputs/procedure")
    for key, actual in (
        ("task_revision_digest", revision.digest),
        ("contract_digest", contract.digest),
        ("artifact_digest", artifact.digest),
        ("task_attestation_digest", attestation.digest),
    ):
        if getattr(node, key) != actual:
            raise ValueError("resolved node does not cite the supplied record composition")


@dataclass(frozen=True)
class PreparedTaskLock:
    """Canonical prepared composition without executable authority."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        validate_lock(read_record(self.canonical_bytes, RECORD_BYTES))

    @classmethod
    def from_json(cls, value: object) -> PreparedTaskLock:
        return cls(bounded_bytes(value, RECORD_BYTES))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, RECORD_BYTES)

    @property
    def kind(self) -> Literal["python", "agent"]:
        return "agent" if self.to_json()["kind"] == "agent" else "python"

    @property
    def node(self) -> ResolvedTaskNode:
        return ResolvedTaskNode.from_json(record(self.to_json()["node"]))

    @property
    def contract(self) -> PreparedTaskContract:
        return PreparedTaskContract.from_json(self.to_json()["contract"])

    @property
    def artifact(self) -> PreparedTaskArtifact:
        if self.kind != "python":
            raise ValueError("agent declarations do not carry Python images")
        return PreparedTaskArtifact.from_json(self.to_json()["artifact"])

    @property
    def revision(self) -> TaskRevisionSpec:
        return TaskRevisionSpec.from_json(record(self.to_json()["revision"]))

    @property
    def attestation(self) -> PreparedTaskAttestation:
        if self.kind != "python":
            raise ValueError("agent declarations have no preparation attestation")
        return PreparedTaskAttestation.from_json(self.to_json()["attestation"])

    @property
    def task_id(self) -> str:
        return self.node.task_id

    @property
    def version(self) -> str:
        return self.node.version

    @property
    def artifact_digest(self) -> str:
        return self.node.artifact_digest

    @property
    def task_revision_digest(self) -> str:
        return self.node.task_revision_digest

    @property
    def task_attestation_digest(self) -> str:
        return self.node.task_attestation_digest

    @property
    def import_path(self) -> str | None:
        if self.kind == "agent":
            return None
        entrypoint_value = record(self.artifact.to_json()["entrypoint"])
        return f"{text(entrypoint_value['module'])}:{text(entrypoint_value['qualname'])}"

    @property
    def may_default(self) -> str:
        return text(record(self.contract.to_json()["intrinsic_policy"])["may_default"])

    @property
    def source_identity(self) -> str | None:
        if self.kind == "agent":
            return None
        value = self.attestation.to_json()["source_identity"]
        return None if value is None else text(value)

    @property
    def produced_by_run(self) -> str | None:
        if self.kind == "agent":
            return None
        value = self.attestation.to_json()["produced_by_run"]
        return None if value is None else text(value)

    @property
    def derived_from(self) -> tuple[str, ...]:
        evidence = self.to_json()["validation"] if self.kind == "agent" else self.attestation.to_json()
        return tuple(text(value) for value in array(evidence["derived_from"]))

    @property
    def declared_dependencies(self) -> dict[str, TaskDependencySpec]:
        return dict(self.revision.declared_dependencies)


@dataclass(frozen=True)
class PreparedTaskVersion:
    """One selected ledger entry around a pure prepared lock."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        _validate_version(read_record(self.canonical_bytes, RECORD_BYTES))

    @classmethod
    def from_json(cls, value: object) -> PreparedTaskVersion:
        return cls(bounded_bytes(value, RECORD_BYTES))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, RECORD_BYTES)

    @property
    def kind(self) -> Literal["python", "agent"]:
        return self.lock.kind

    @property
    def lock(self) -> PreparedTaskLock:
        return PreparedTaskLock.from_json(self.to_json()["lock"])

    @property
    def task_id(self) -> str:
        return self.lock.task_id

    @property
    def version(self) -> str:
        return self.lock.version

    @property
    def base_version(self) -> str | None:
        value = self.to_json()["base_version"]
        return value if isinstance(value, str) else None

    @property
    def status(self) -> str:
        value = self.to_json()["status"]
        assert isinstance(value, str)
        return value

    @property
    def metadata(self) -> dict[str, Any]:
        return record(self.to_json()["metadata"])

    @property
    def contract(self) -> PreparedTaskContract:
        return self.lock.contract

    @property
    def artifact(self) -> PreparedTaskArtifact:
        return self.lock.artifact

    @property
    def revision(self) -> TaskRevisionSpec:
        return self.lock.revision

    @property
    def attestation(self) -> PreparedTaskAttestation:
        return self.lock.attestation

    @property
    def import_path(self) -> str | None:
        return self.lock.import_path

    @property
    def may_default(self) -> str:
        return self.lock.may_default

    @property
    def task_revision_digest(self) -> str:
        return self.lock.task_revision_digest

    @property
    def task_attestation_digest(self) -> str:
        return self.lock.task_attestation_digest

    @property
    def artifact_digest(self) -> str:
        return self.lock.artifact_digest

    @property
    def source_identity(self) -> str | None:
        return self.lock.source_identity

    @property
    def produced_by_run(self) -> str | None:
        return self.lock.produced_by_run

    @property
    def derived_from(self) -> tuple[str, ...]:
        return self.lock.derived_from

    @property
    def declared_dependencies(self) -> dict[str, TaskDependencySpec]:
        return self.lock.declared_dependencies


def _validate_version(value: object, *, identity: str | None = None) -> None:
    item = record(value)
    lock = record(item.get("lock"))
    expected = {"lock", "base_version", "status", "metadata"}
    if lock.get("kind") == "python":
        expected.add("artifact_ref")
    fields(item, expected)
    validate_lock(lock)
    node = record(lock["node"])
    if identity is not None and node["task_id"] != identity:
        raise ValueError("task ledger node identity/version mismatch")
    if item["base_version"] is not None:
        text(item["base_version"])
    if item["status"] not in {"draft", "active", "superseded"}:
        raise ValueError("invalid task version status")
    record(item["metadata"])
    if lock["kind"] == "python":
        validate_artifact_ref(item["artifact_ref"], PreparedTaskArtifact.from_json(lock["artifact"]))


def prepared_task_lock(
    *,
    contract: PreparedTaskContract,
    artifact: PreparedTaskArtifact,
    revision: TaskRevisionSpec,
    attestation: PreparedTaskAttestation,
    node: ResolvedTaskNode,
) -> PreparedTaskLock:
    """Construct the single prepared-lock epoch from canonical component values."""
    return PreparedTaskLock.from_json(
        {
            "schema": LOCK_SCHEMA,
            "kind": "python",
            "contract": contract.to_json(),
            "artifact": artifact.to_json(),
            "revision": revision.to_json(),
            "attestation": attestation.to_json(),
            "node": node.to_json(),
        }
    )


def validate_artifact_envelope(value: object) -> PreparedTaskArtifact:
    """Require the exact prepared artifact envelope and component references."""
    data = record(value)
    fields(data, {"schema", "artifact_digest", "artifact_spec", "images"})
    if data["schema"] != ARTIFACT_ENVELOPE_SCHEMA:
        raise ValueError("unsupported artifact envelope epoch")
    artifact = PreparedTaskArtifact.from_json(data["artifact_spec"])
    spec = artifact.to_json()
    if data["artifact_digest"] != artifact.digest or data["images"] != [spec["runtime_image"], spec["task_image"]]:
        raise ValueError("artifact envelope citations disagree")
    return artifact


def validate_artifact_ref(value: object, artifact: PreparedTaskArtifact) -> None:
    """Validate inert retrieval citations without interpreting core coordinates."""
    data = record(value)
    fields(data, {"schema", "artifact_digest", "runtime_image", "task_image"})
    if data["schema"] != ARTIFACT_REF_SCHEMA or data["artifact_digest"] != artifact.digest:
        raise ValueError("artifact retrieval reference differs from artifact")
    images = [record(data[key]) for key in ("runtime_image", "task_image")]
    for key, image in zip(("runtime_image", "task_image"), images, strict=True):
        if record(image.get("ref")) != artifact.to_json()[key]:
            raise ValueError("stored image semantic citation differs from artifact")
    coordinates = ("store_id", "resource_id", "head")
    if tuple(images[0].get(key) for key in coordinates) != tuple(images[1].get(key) for key in coordinates):
        raise ValueError("artifact components must cite the same retained candidate")


def validate_ledger(value: object) -> dict[str, Any]:
    """Validate task/version envelopes and pure lock/citation composition."""
    data = read_record(bounded_bytes(value))
    fields(data, {"schema", "tasks"})
    if data["schema"] != LEDGER_SCHEMA:
        raise ValueError("unsupported prepared ledger epoch")
    for identity, versions in record(data["tasks"]).items():
        task_id(identity)
        seen: set[str] = set()
        active = 0
        kinds: set[str] = set()
        for raw in array(versions):
            _validate_version(raw, identity=identity)
            item = record(raw)
            lock = record(item["lock"])
            node = record(lock["node"])
            kinds.add(text(lock["kind"]))
            if len(kinds) > 1:
                raise ValueError("task versions cannot change implementation kind")
            version = text(node["version"])
            if (
                not version.startswith("v")
                or not version[1:].isdigit()
                or str(int(version[1:])) != version[1:]
                or int(version[1:]) < 1
            ):
                raise ValueError("prepared ledger requires canonical positive version allocation")
            if version in seen:
                raise ValueError("task ledger node identity/version mismatch")
            seen.add(version)
            active += item["status"] == "active"
        if active > 1:
            raise ValueError("multiple active versions for one task")
    return data


__all__ = [
    "ARTIFACT_ENVELOPE_SCHEMA",
    "ARTIFACT_REF_SCHEMA",
    "ARTIFACT_SCHEMA",
    "ATTESTATION_SCHEMA",
    "IMAGE_SCHEMA",
    "LEDGER_SCHEMA",
    "LOCK_SCHEMA",
    "WRITER_NAME",
    "PreparedTaskArtifact",
    "PreparedTaskAttestation",
    "PreparedTaskLock",
    "PreparedTaskVersion",
    "declaration_inputs",
    "declaration_record",
    "prepared_task_lock",
    "procedure_digest",
    "validate_artifact_envelope",
    "validate_artifact_ref",
    "validate_image_citation",
    "validate_ledger",
    "validate_lock",
    "validate_prepared_platform",
]
