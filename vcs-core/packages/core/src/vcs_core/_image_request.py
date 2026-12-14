"""Host records for stored image retrieval and attempt-owned materialization."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any

from vcs_core._file_image import FileImageRef
from vcs_core._preparation_records import (
    PREPARATION_PROFILE,
    PREPARATION_PROFILES,
    canonical,
    owned_reference,
    reference_context,
    require_digest,
)


@dataclass(frozen=True)
class StoredFileImage:
    ref: FileImageRef
    store_id: str
    resource_id: str
    head: str
    manifest_path: str

    def __post_init__(self) -> None:
        if type(self.ref) is not FileImageRef:
            raise ValueError("stored image requires an exact semantic reference")
        for value in (self.store_id, self.resource_id):
            if type(value) is not str or not value or len(value.encode()) > 512:
                raise ValueError("invalid stored image coordinates")
        if type(self.head) is not str or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.head) is None:
            raise ValueError("image head must be an immutable Git object ID")
        if (
            type(self.manifest_path) is not str
            or self.manifest_path != f"data/images/{self.ref.digest[7:]}/manifest.json"
        ):
            raise ValueError("image manifest path disagrees with semantic reference")

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, value: dict[str, Any]) -> StoredFileImage:
        if type(value) is not dict or set(value) != {"ref", "store_id", "resource_id", "head", "manifest_path"}:
            raise ValueError("invalid stored image record")
        ref = value["ref"]
        if type(ref) is not dict or set(ref) != {"schema", "digest"}:
            raise ValueError("invalid image reference")
        return cls(FileImageRef(**ref), value["store_id"], value["resource_id"], value["head"], value["manifest_path"])


@dataclass(frozen=True)
class PreparationImageRequest:
    attempt_id: str
    runtime_image: StoredFileImage
    task_image: StoredFileImage
    profile: str = PREPARATION_PROFILE

    def __post_init__(self) -> None:
        if type(self.attempt_id) is not str or not 1 <= len(self.attempt_id.encode()) <= 128:
            raise ValueError("invalid image attempt identity")
        if type(self.runtime_image) is not StoredFileImage or type(self.task_image) is not StoredFileImage:
            raise ValueError("image request requires exact stored references")
        if type(self.profile) is not str or self.profile not in PREPARATION_PROFILES:
            raise ValueError("unsupported image profile")

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(canonical(asdict(self))).hexdigest()


@dataclass(frozen=True)
class PreparationImageCleanup:
    state: str
    residue_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.state) is not str or self.state not in ("clean", "retry_required"):
            raise ValueError("invalid image cleanup state")
        if (self.state == "clean") != (self.residue_ref is None):
            raise ValueError("image cleanup residue disagrees with state")
        if self.residue_ref is not None:
            reference_context("preparation-image", self.residue_ref)


def validate_image_owner(value: dict[str, Any]) -> None:
    """Refuse malformed durable custody before making a recovery decision."""
    if set(value) != {
        "schema",
        "residue_ref",
        "request_digest",
        "attempt_id",
        "profile",
        "images",
        "digest",
        "state",
        "hold",
        "close_requested",
    }:
        raise ValueError("invalid image owner fields")
    if value["schema"] != "vcs_core.preparation_image_owner.v5":
        raise ValueError("unsupported image custody schema")
    if type(value["images"]) is not list or len(value["images"]) != 2:
        raise ValueError("image owner requires both component citations")
    runtime, task = (StoredFileImage.from_json(item) for item in value["images"])
    request = PreparationImageRequest(value["attempt_id"], runtime, task, profile=value["profile"])
    context = reference_context("preparation-image", value["residue_ref"])
    expected_ref = owned_reference("preparation-image", context, request.attempt_id)
    if request.digest != value["request_digest"] or expected_ref != value["residue_ref"]:
        raise ValueError("image owner request correlation mismatch")
    require_digest(value["digest"])
    state = value["state"]
    if type(state) is not str or state not in {"creating", "ready", "active", "used", "closed"}:
        raise ValueError("invalid image custody state")
    if type(value["close_requested"]) is not bool or (state == "closed" and not value["close_requested"]):
        raise ValueError("invalid image release request")
    hold = value["hold"]
    if state != "active":
        if hold is not None:
            raise ValueError("inactive image cannot carry process custody")
    else:
        if type(hold) is not dict or set(hold) != {"request_digest", "residue_ref"}:
            raise ValueError("active image requires exact process custody")
        require_digest(hold["request_digest"])
        expected = owned_reference("preparation", context, request.attempt_id, hold["request_digest"])
        if hold["residue_ref"] != expected:
            raise ValueError("image process hold correlation mismatch")
