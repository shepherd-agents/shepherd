"""Inert registration ingress and receipts. These values never issue authority."""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any, BinaryIO, cast

from vcs_core.file_images import CapturedFileImage, FileImageManifest, FileImageRef
from vcs_core.runtime_api import PreparationBootstrapPolicy, PreparationLimits, validate_preparation_environment
from vcs_core.spi import RawFilePut

from shepherd_dialect.workspace_control._prepared_json import array, fields, record
from shepherd_dialect.workspace_control.identities import TaskRef
from shepherd_dialect.workspace_control.prepared_admin import (
    bounded_bytes,
    context,
    dependencies,
    digest,
    entrypoint,
    oid,
    policy,
    provenance,
    read_record,
    task_id,
    text,
)

REQUEST_SCHEMA = "shepherd.registration_request.v3"
AGENT_REQUEST_SCHEMA = "shepherd.agent_registration_request.v1"
ADMITTED_SCHEMA = "shepherd.admitted_registration.v2"
RECEIPT_SCHEMA = "shepherd.registration_receipt.v1"
CEILING_PROVENANCE_METADATA_KEY = "shepherd.ceiling_provenance"
DERIVED_FROM_CALLABLE_METADATA_KEY = "shepherd.derived_from_callable"
CEILING_INTENT_DERIVE = "derive"
CEILING_INTENT_EXPLICIT = "explicit"
CEILING_INTENT_LITERAL = "literal"
UNSUPPORTED_PRODUCER = (
    "Optional producer attribution (produced_by_run or source_identity) is unsupported. "
    "Register source text or a unique import path without attribution and run by the returned task ID."
)
FRAME_BYTES = 16 * 1024 * 1024
CONTENT_BYTES = 4 * 1024 * 1024
MANIFEST_BYTES = 1024 * 1024


@dataclass(frozen=True)
class RegistrationRequest:
    """Immutable canonical client input; no host capability."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        data = read_record(self.canonical_bytes)
        common = {
            "schema",
            "operation_id",
            "context_id",
            "expected_world_oid",
            "task_id",
            "base_version",
            "declared_dependencies",
            "provenance",
            "metadata",
            "intrinsic_policy",
            "ceiling_intent",
        }
        if data.get("schema") == AGENT_REQUEST_SCHEMA:
            fields(data, common | {"contract"})
        elif data.get("schema") == REQUEST_SCHEMA:
            fields(data, common | {"task_image", "content", "entrypoint", "environment"})
        else:
            raise ValueError("unsupported registration request epoch")
        text(data["operation_id"], limit=128)
        context(data["context_id"])
        if data["expected_world_oid"] is not None:
            oid(data["expected_world_oid"])
        task_id(data["task_id"])
        if data["base_version"] is not None:
            TaskRef(f"{data['task_id']}@{text(data['base_version'])}")

        policy(data["intrinsic_policy"])
        intent = data["ceiling_intent"]
        if intent == CEILING_INTENT_EXPLICIT:
            if data["intrinsic_policy"] not in ({"may_default": "ReadOnly"}, {"may_default": "ReadWrite"}):
                raise ValueError("explicit ceiling intent requires a concrete admitted policy")
        elif intent in (CEILING_INTENT_DERIVE, CEILING_INTENT_LITERAL):
            if data["intrinsic_policy"] != {}:
                raise ValueError("derive or literal ceiling intent requires an empty admitted policy")
        else:
            raise ValueError("unsupported registration ceiling intent")
        dependencies(data["declared_dependencies"])
        provenance(data["provenance"])
        if data["provenance"]["produced_by_run"] is not None or data["provenance"]["source_identity"] is not None:
            raise ValueError(UNSUPPORTED_PRODUCER)
        metadata = record(data["metadata"])
        if CEILING_PROVENANCE_METADATA_KEY in metadata or DERIVED_FROM_CALLABLE_METADATA_KEY in metadata:
            raise ValueError("registration metadata contains a reserved provenance key")
        if data["schema"] == AGENT_REQUEST_SCHEMA:
            from shepherd_dialect.workspace_control.agent_contract import validate_agent_contract
            from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract

            if intent != CEILING_INTENT_DERIVE:
                raise ValueError("agent declarations require an annotation-derived ceiling")
            validate_agent_contract(data["task_id"], PreparedTaskContract.from_json(data["contract"]))
        else:
            entrypoint(data["entrypoint"])
            validate_preparation_environment(data["environment"])
            self._image(data)

    @property
    def is_agent(self) -> bool:
        return bool(self.to_json()["schema"] == AGENT_REQUEST_SCHEMA)

    @staticmethod
    def _image(data: dict[str, Any]) -> CapturedFileImage:
        manifest = FileImageManifest.from_json(data["task_image"])
        if len(manifest.canonical_bytes) > MANIFEST_BYTES:
            raise ValueError("registration image manifest exceeds byte limit")
        entries = manifest.entries()
        if len(entries) > 10_000 or any(e["path"] != "." and e["path"].split("/")[0] != "task" for e in entries):
            raise ValueError("registration image must contain only the task namespace")
        expected: dict[str, int] = {}
        for entry in entries:
            if entry["kind"] == "file":
                previous = expected.setdefault(entry["sha256"], entry["size"])
                if previous != entry["size"]:
                    raise ValueError("task manifest gives inconsistent sizes for one content digest")
        content = record(data["content"])
        if set(content) != set(expected):
            raise ValueError("task content must contain exactly the manifest's digests")
        blobs = []
        total = 0
        for sha, size in expected.items():
            encoded = content[sha]
            if type(encoded) is not str or len(encoded) != 4 * ((size + 2) // 3):
                raise ValueError("invalid task content encoding/size")
            raw = base64.b64decode(encoded, validate=True)
            total += len(raw)
            if total > CONTENT_BYTES or len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError("task content exceeds bounds or disagrees with manifest")
            if base64.b64encode(raw).decode("ascii") != encoded:
                raise ValueError("task content must use canonical base64")
            blobs.append(RawFilePut("blobs/" + sha, raw))
        return CapturedFileImage(manifest, tuple(blobs))

    @classmethod
    def from_json(cls, value: object) -> RegistrationRequest:
        return cls(bounded_bytes(value))

    @classmethod
    def read_frame(cls, stream: BinaryIO) -> RegistrationRequest:
        """One newline-delimited frame, bounded before decoding; transport remains separate."""
        raw = stream.readline(FRAME_BYTES + 1)
        if len(raw) > FRAME_BYTES or not raw.endswith(b"\n"):
            raise ValueError("registration frame exceeds limit or lacks framing")
        return cls(raw[:-1])

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes)

    def captured_image(self) -> CapturedFileImage:
        return self._image(self.to_json())


def bootstrap_projection(authority: PreparationBootstrapPolicy) -> dict[str, Any]:
    """Freeze only the independently configured admission fields."""
    value = authority.to_json()
    return {key: value[key] for key in ("runtime_image", "profile", "launch", "limits", "context_id")}


def validate_bootstrap(value: object) -> None:
    """Validate inert bootstrap fields without acquiring a host context."""
    from pathlib import Path

    data = record(value)
    fields(data, {"runtime_image", "profile", "launch", "limits", "context_id"})
    context(data["context_id"])
    image = record(data["runtime_image"])
    fields(image, {"schema", "digest"})
    launch = record(data["launch"])
    fields(launch, {"interpreter", "bootstrap", "import_paths", "cwd"})
    limits = record(data["limits"])
    fields(limits, set(asdict(PreparationLimits())))
    # Construction is pure; do not call to_json(), which would obtain a context.
    values = cast("dict[str, Any]", data)
    PreparationBootstrapPolicy(
        Path("/"),
        FileImageRef(**values["runtime_image"]),
        "shepherd.task_artifacts",
        text(values["launch"]["interpreter"]),
        text(values["launch"]["bootstrap"]),
        tuple(text(path) for path in array(launch["import_paths"])),
        text(values["launch"]["cwd"]),
        PreparationLimits(**values["limits"]),
        values["profile"],
    )


@dataclass(frozen=True)
class AdmittedRegistration:
    """Recorded client input and independently frozen bootstrap policy."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        data = read_record(self.canonical_bytes, FRAME_BYTES)
        fields(data, {"schema", "input", "bootstrap"})
        if data["schema"] != ADMITTED_SCHEMA:
            raise ValueError("unsupported admitted registration epoch")
        request = RegistrationRequest.from_json(data["input"])
        if request.is_agent:
            if data["bootstrap"] is not None:
                raise ValueError("agent declarations cannot carry bootstrap authority")
            return
        validate_bootstrap(data["bootstrap"])
        if request.to_json()["context_id"] != data["bootstrap"]["context_id"]:
            raise ValueError("admitted request context differs from bootstrap")

    @classmethod
    def from_json(cls, value: object) -> AdmittedRegistration:
        return cls(bounded_bytes(value, FRAME_BYTES))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, FRAME_BYTES)

    @property
    def request(self) -> RegistrationRequest:
        return RegistrationRequest.from_json(self.to_json()["input"])

    @property
    def digest(self) -> str:
        return digest(self.canonical_bytes)


@dataclass(frozen=True)
class RegistrationReceipt:
    """Observed operation state with cleanup independent of publication."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        data = read_record(self.canonical_bytes, 65_536)
        fields(
            data,
            {
                "schema",
                "operation_ref",
                "request_digest",
                "journal_oid",
                "state",
                "outcome",
                "world_oid",
                "selected_heads",
                "cleanup_pending",
            },
        )
        if data["schema"] != RECEIPT_SCHEMA:
            raise ValueError("unsupported registration receipt")
        if (
            type(data["operation_ref"]) is not str
            or re.fullmatch(r"publication:v1:[0-9a-f]{32}:[0-9a-f]{64}", data["operation_ref"]) is None
        ):
            raise ValueError("invalid registration operation reference")
        FileImageRef(data["request_digest"])
        oid(data["journal_oid"])
        if data["state"] not in {
            "opened",
            "prepared",
            "finalized",
            "world_committed",
            "publishing",
            "published",
            "closed",
            "failed",
            "archived",
        }:
            raise ValueError("invalid registration state")
        if data["outcome"] not in {
            "pending",
            "published",
            "published_recovery_required",
            "conflict",
            "refused",
            "cancelled",
            "recovery_required",
        }:
            raise ValueError("invalid registration outcome")
        if type(data["cleanup_pending"]) is not bool:
            raise ValueError("cleanup_pending must be boolean")
        heads = record(data["selected_heads"])
        for binding, head in heads.items():
            text(binding)
            oid(head)
        published = data["outcome"] in {"published", "published_recovery_required"}
        if published:
            oid(data["world_oid"])
            if not heads:
                raise ValueError("published receipt requires selected heads")
        elif data["world_oid"] is not None or heads:
            raise ValueError("unpublished receipt cannot guess selected state")

    @classmethod
    def from_json(cls, value: object) -> RegistrationReceipt:
        return cls(bounded_bytes(value, 65_536))

    def to_json(self) -> dict[str, Any]:
        return read_record(self.canonical_bytes, 65_536)
