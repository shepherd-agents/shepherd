"""Immutable records for host-authorized bounded preparation."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from typing import Any

PREPARATION_CAPABILITY_VERSION = "v4"
PREPARATION_PROFILE = "macos-cpython312-nochild.v2"
LINUX_PREPARATION_PROFILE = "linux-glibc-cpython312-nochild.v1"
PREPARATION_PROFILES = (PREPARATION_PROFILE, LINUX_PREPARATION_PROFILE)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_OUTCOMES = {"exited", "refused", "launch_failed", "timed_out", "output_limit", "cancelled", "supervision_failed"}


def canonical(value: object) -> bytes:
    """Encode host-owned mechanism records, never worker declarations."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value: object) -> str:
    """Identify the complete canonical request projection."""
    return "sha256:" + hashlib.sha256(canonical(value)).hexdigest()


def exact_int(value: object, maximum: int, *, minimum: int = 0) -> None:
    """Reject bool/coercions as well as out-of-policy budgets."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("preparation integer is outside its exact bounds")


def require_digest(value: object) -> None:
    if type(value) is not str or _DIGEST.fullmatch(value) is None:
        raise ValueError("preparation requires a SHA-256 identity")


def reference_context(kind: str, reference: str) -> str:
    """Validate a mechanism reference and return its administrative ownership scope."""
    if kind not in {"preparation", "preparation-image"}:
        raise ValueError("unknown preparation reference kind")
    if type(reference) is not str or re.fullmatch(kind + r":v2:[0-9a-f]{32}:[0-9a-f]{64}", reference) is None:
        raise ValueError("invalid scoped preparation residue reference")
    return reference.split(":")[2]


def owned_reference(kind: str, context: str, attempt_id: str, request_digest: str | None = None) -> str:
    """Issue exact attempt correlation without putting operational scope in content identity."""
    if type(attempt_id) is not str or not 1 <= len(attempt_id.encode()) <= 128:
        raise ValueError("invalid preparation attempt identity")
    identity = hashlib.sha256(attempt_id.encode()).hexdigest()
    if kind == "preparation":
        require_digest(request_digest)
        identity = digest({"attempt_id": attempt_id, "request_digest": request_digest})[7:]
    reference = f"{kind}:v2:{context}:{identity}"
    reference_context(kind, reference)
    return reference


@dataclass(frozen=True)
class PreparationLimits:
    """Independent wall, cleanup and stream budgets; no CPU/memory quota claim."""

    wall_ms: int = 30_000
    cleanup_ms: int = 3_000
    stdout_bytes: int = 65_536
    stderr_bytes: int = 8_192

    def __post_init__(self) -> None:
        for value, maximum in zip(asdict(self).values(), (30_000, 3_000, 65_536, 8_192), strict=True):
            exact_int(value, maximum, minimum=1)


@dataclass(frozen=True)
class PreparationPolicy:
    """Explicit host workspace configuration; declarations cannot widen it."""

    staging_root: Path
    image_digests: tuple[str, ...]
    limits: PreparationLimits = PreparationLimits()
    profile: str = PREPARATION_PROFILE

    def __post_init__(self) -> None:
        if self.profile not in PREPARATION_PROFILES or type(self.limits) is not PreparationLimits:
            raise ValueError("unsupported preparation policy")
        if type(self.image_digests) is not tuple or not self.image_digests:
            raise ValueError("preparation policy needs a fixed image allowlist")
        for value in self.image_digests:
            require_digest(value)
        root = Path(self.staging_root).absolute()
        if any(ord(c) < 32 for c in str(root)):
            raise ValueError("preparation staging path contains control characters")
        object.__setattr__(self, "staging_root", root)


class PreparationCancellation:
    """A host-owned signal token with no user callbacks."""

    def __init__(self) -> None:
        self._event = Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


@dataclass(frozen=True)
class PreparationCleanup:
    """Observed launch cleanup, separate from image-store pins and publication."""

    state: str
    residue_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.state) is not str or self.state not in {"clean", "retry_required"}:
            raise ValueError("unknown preparation cleanup state")
        if (self.state == "clean") != (self.residue_ref is None):
            raise ValueError("cleanup state and residue disagree")
        if self.residue_ref is not None:
            reference_context("preparation", self.residue_ref)


@dataclass(frozen=True)
class PreparationResult:
    """Host-observed process facts; stdout remains untrusted bytes."""

    attempt_id: str
    request_digest: str
    outcome: str
    returncode: int | None
    stdout: bytes
    stderr: bytes
    stdout_bytes: int
    stderr_bytes: int
    elapsed_ms: int
    cleanup: PreparationCleanup
    residue_ref: str
    profile: str = PREPARATION_PROFILE
    schema: str = "vcs_core.preparation_result.v2"

    def __post_init__(self) -> None:
        require_digest(self.request_digest)
        if type(self.attempt_id) is not str or not self.attempt_id or len(self.attempt_id) > 128:
            raise ValueError("invalid preparation attempt identity")
        context = reference_context("preparation", self.residue_ref)
        if self.residue_ref != owned_reference("preparation", context, self.attempt_id, self.request_digest):
            raise ValueError("preparation result ownership mismatch")
        if self.schema != "vcs_core.preparation_result.v2" or self.profile not in PREPARATION_PROFILES:
            raise ValueError("unsupported preparation result")
        if (
            type(self.outcome) is not str
            or self.outcome not in _OUTCOMES
            or type(self.cleanup) is not PreparationCleanup
        ):
            raise ValueError("invalid preparation outcome")
        if self.cleanup.residue_ref not in (None, self.residue_ref):
            raise ValueError("preparation result redirects cleanup")
        if self.returncode is not None and type(self.returncode) is not int:
            raise ValueError("returncode requires a reaped integer status")
        if self.outcome == "exited" and self.returncode is None:
            raise ValueError("an exited worker must have a reaped status")
        for stream, count, maximum in (
            (self.stdout, self.stdout_bytes, 65_536),
            (self.stderr, self.stderr_bytes, 8_192),
        ):
            exact_int(count, maximum + 1)
            if (
                type(stream) is not bytes
                or len(stream) > min(count, maximum)
                or count not in {len(stream), len(stream) + 1}
            ):
                raise ValueError("invalid bounded preparation stream")
        exact_int(self.elapsed_ms, 2**63 - 1)

    def to_json(self) -> dict[str, Any]:
        value = asdict(self)
        value["stdout"] = base64.b64encode(self.stdout).decode("ascii")
        value["stderr"] = base64.b64encode(self.stderr).decode("ascii")
        return value

    @classmethod
    def from_json(cls, value: dict[str, Any]) -> PreparationResult:
        """Read host receipts with exact fields; never interpret a worker envelope here."""
        expected = {
            "schema",
            "attempt_id",
            "request_digest",
            "profile",
            "outcome",
            "returncode",
            "stdout",
            "stderr",
            "stdout_bytes",
            "stderr_bytes",
            "elapsed_ms",
            "cleanup",
            "residue_ref",
        }
        if type(value) is not dict or set(value) != expected:
            raise ValueError("invalid preparation result fields")
        data = dict(value)
        cleanup = data.pop("cleanup")
        if type(cleanup) is not dict or set(cleanup) != {"state", "residue_ref"}:
            raise ValueError("invalid preparation cleanup fields")
        for stream in ("stdout", "stderr"):
            if type(data[stream]) is not str:
                raise ValueError("invalid encoded preparation stream")
            data[stream] = base64.b64decode(data[stream], validate=True)
        return cls(**data, cleanup=PreparationCleanup(**cleanup))
