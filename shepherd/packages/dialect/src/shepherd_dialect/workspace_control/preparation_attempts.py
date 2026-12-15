"""Effectful ownership of bounded declaration attempts, before registry publication.

This coordinator consumes a host-issued mechanism capability and host artifact
correlation. It does not capture images, issue authority, or publish registrations.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vcs_core.runtime_api import (
    PreparationCancellation,
    PreparationCapability,
    PreparationCleanup,
    PreparationImageCleanup,
    PreparationRequest,
    PreparationResult,
)

from shepherd_dialect.workspace_control._prepared_json import canonical_bytes, fields, read_json, record
from shepherd_dialect.workspace_control.prepared_contracts import (
    DERIVE_CEILING_INTENT,
    PREPARE_DECLARATION_SCHEMA,
    PREPARE_DERIVED_DECLARATION_SCHEMA,
    PREPARED_CONTRACT_SCHEMA,
    PreparedTaskContract,
    admit_prepared_declaration,
)
from shepherd_dialect.workspace_control.task_values import TASK_VALUE_SCHEMA

if TYPE_CHECKING:
    from collections.abc import Iterator

from contextlib import contextmanager

_SCHEMA = "shepherd.preparation_attempt.v3"
_STATES = {"image", "created", "preparing", "prepared", "refused", "cleanup_pending", "closed"}


@dataclass(frozen=True)
class PreparationAttempt:
    """Durable host correlations and observed cleanup, never publication evidence."""

    attempt_id: str
    request_digest: str | None
    artifact_digest: str
    state: str
    mechanism_ref: str | None
    mechanism_result: PreparationResult | None = None
    residue_ref: str | None = None
    diagnostic: str = ""
    image_cleanup: PreparationImageCleanup | None = None
    schema: str = _SCHEMA

    def __post_init__(self) -> None:
        if type(self.attempt_id) is not str or not self.attempt_id or len(self.attempt_id.encode()) > 128:
            raise ValueError("invalid preparation attempt identity")
        for value in (self.artifact_digest, *((self.request_digest,) if self.request_digest is not None else ())):
            if type(value) is not str or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
                raise ValueError("invalid preparation attempt digest")
        if type(self.state) is not str or self.state not in _STATES or self.schema != _SCHEMA:
            raise ValueError("invalid preparation attempt state/schema")
        if type(self.diagnostic) is not str or len(self.diagnostic) > 1024:
            raise ValueError("invalid preparation diagnostic")
        if self.mechanism_ref is not None:
            PreparationCleanup("retry_required", self.mechanism_ref)
        if (self.request_digest is None) != (self.mechanism_ref is None):
            raise ValueError("attempt process correlation must be complete or explicitly absent")
        if self.mechanism_ref is None and self.state not in {"image", "closed"}:
            raise ValueError("process attempt requires a durable request correlation")
        if self.state == "image" and (self.mechanism_ref is not None or self.image_cleanup is None):
            raise ValueError("image acquisition retains cleanup before process intent exists")
        if self.residue_ref not in (None, self.mechanism_ref):
            raise ValueError("preparation residue disagrees with its owner")
        if self.state in {"created", "preparing", "cleanup_pending"} and self.residue_ref is None:
            raise ValueError("unfinished preparation must retain its cleanup correlation")
        if self.state in {"prepared", "refused", "closed"} and self.residue_ref is not None:
            raise ValueError("terminal preparation cannot hide pending cleanup")
        result = self.mechanism_result
        if self.image_cleanup is not None and type(self.image_cleanup) is not PreparationImageCleanup:
            raise ValueError("attempt image cleanup requires exact mechanism observation")
        if result is not None and (
            type(result) is not PreparationResult
            or result.attempt_id != self.attempt_id
            or result.request_digest != self.request_digest
            or result.residue_ref != self.mechanism_ref
        ):
            raise ValueError("preparation mechanism result disagrees with its owner")
        if self.state == "prepared" and (
            result is None or result.outcome != "exited" or result.returncode != 0 or result.cleanup.state != "clean"
        ):
            raise ValueError("prepared state requires observed clean zero exit")

    def to_json(self) -> dict[str, Any]:
        value = asdict(self)
        value["mechanism_result"] = None if self.mechanism_result is None else self.mechanism_result.to_json()
        return value

    @classmethod
    def from_json(cls, value: object) -> PreparationAttempt:
        data = record(value)
        fields(
            data,
            {
                "schema",
                "attempt_id",
                "request_digest",
                "artifact_digest",
                "state",
                "mechanism_result",
                "residue_ref",
                "mechanism_ref",
                "diagnostic",
                "image_cleanup",
            },
        )
        # Construction performs exact runtime validation of every administrative field.
        copied: dict[str, Any] = dict(data)
        raw = copied.pop("mechanism_result")
        result = None if raw is None else PreparationResult.from_json(raw)
        image = copied.pop("image_cleanup")
        if image is not None:
            fields(record(image), {"state", "residue_ref"})
        cleanup = None if image is None else PreparationImageCleanup(**image)
        return cls(**copied, mechanism_result=result, image_cleanup=cleanup)


def read_preparation_attempt(root: Path, attempt_id: str) -> PreparationAttempt | None:
    """Read an existing dialect owner without issuing authority or creating directories."""
    if type(attempt_id) is not str or not 1 <= len(attempt_id.encode()) <= 128:
        raise ValueError("invalid attempt identity")
    path = root / (hashlib.sha256(attempt_id.encode()).hexdigest() + ".json")
    try:
        with path.open("rb") as stream:
            raw = stream.read(262_145)
    except FileNotFoundError:
        return None
    from shepherd_dialect.workspace_control.task_wire import decode_task_json

    attempt = PreparationAttempt.from_json(decode_task_json(raw, max_bytes=262_144))
    if attempt.attempt_id != attempt_id:
        raise ValueError("attempt journal identity mismatch")
    return attempt


def _refusal_hint(stderr: bytes) -> str:
    """Show a static hint only. Worker diagnostics are untrusted, never authorization."""
    last = stderr.rstrip().split(b"\n")[-1]
    if last.startswith((b"SyntaxError:", b"IndentationError:", b"TabError:")):
        return "Worker reported a syntax error. Check the submitted module against CPython 3.12."
    if last.startswith((b"ImportError:", b"ModuleNotFoundError:")):
        return (
            "Worker reported an import error. Use the CPython 3.12 standard library and Shepherd task types. "
            "Client packages are unavailable inside managed Python."
        )
    return "preparation did not complete with an uncancelled clean zero exit"


class PreparationAttemptError(ValueError):
    """An owned preparation failed; its durable record retains cleanup responsibility."""

    def __init__(self, attempt: PreparationAttempt) -> None:
        self.attempt = attempt
        super().__init__(attempt.diagnostic or f"preparation attempt is {attempt.state}")


class PreparedDeclarationAttempts:
    """Serialize an attempt, record it before launch, and admit only clean worker bytes."""

    def __init__(self, root: Path, capability: PreparationCapability) -> None:
        if type(capability) is not PreparationCapability:
            raise ValueError("attempt ownership requires an issued preparation capability")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
            raise ValueError("attempt journal must be a private host-owned directory")
        self._root = root.resolve()
        self._capability = capability

    def _path(self, attempt_id: str) -> Path:
        if type(attempt_id) is not str or not attempt_id or len(attempt_id.encode()) > 128:
            raise ValueError("invalid attempt identity")
        return self._root / (hashlib.sha256(attempt_id.encode()).hexdigest() + ".json")

    @contextmanager
    def _locked(self, attempt_id: str) -> Iterator[None]:
        with self._path(attempt_id).with_suffix(".lock").open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def _write(self, attempt: PreparationAttempt) -> None:
        raw = json.dumps(attempt.to_json(), sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if len(raw) > 262_144:
            raise ValueError("oversized preparation attempt journal")
        with tempfile.NamedTemporaryFile(dir=self._root, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                temporary.replace(self._path(attempt.attempt_id))
            finally:
                temporary.unlink(missing_ok=True)
        fd = os.open(self._root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def read(self, attempt_id: str) -> PreparationAttempt:
        """Read a complete journal record without inferring publication or renewed authority."""
        attempt = read_preparation_attempt(self._root, attempt_id)
        if attempt is None:
            raise FileNotFoundError("unknown preparation attempt")
        if attempt.request_digest is not None and attempt.mechanism_ref != self._capability.residue_ref(
            attempt_id, attempt.request_digest
        ):
            raise ValueError("attempt journal identity mismatch")
        return attempt

    def begin_image(self, attempt_id: str, *, artifact_digest: str) -> PreparationAttempt:
        """Record acquisition intent before leasing; no process can precede this owner."""
        with self._locked(attempt_id):
            if self._path(attempt_id).exists():
                raise ValueError("image attempt already belongs to a retained preparation")
            attempt = PreparationAttempt(
                attempt_id,
                None,
                artifact_digest,
                "image",
                None,
                image_cleanup=PreparationImageCleanup("retry_required", self._capability.image_residue_ref(attempt_id)),
            )
            self._write(attempt)
            return attempt

    def record_image_cleanup(self, attempt_id: str, cleanup: PreparationImageCleanup) -> PreparationAttempt:
        """Retain the independently observed image disposition in the existing attempt envelope."""
        if cleanup.residue_ref not in (None, self._capability.image_residue_ref(attempt_id)):
            raise ValueError("image cleanup belongs to another attempt")
        with self._locked(attempt_id):
            attempt = replace(self.read(attempt_id), image_cleanup=cleanup)
            self._write(attempt)
            return attempt

    def prepare(
        self,
        request: PreparationRequest,
        *,
        artifact_digest: str,
        intrinsic_policy: object,
        cancellation: PreparationCancellation | None = None,
    ) -> PreparedTaskContract:
        """Return an admitted contract; a prepared attempt remains unpublished."""
        envelope = record(read_json(request.stdin))
        schema = envelope.get("schema")
        derive_policy = schema == PREPARE_DERIVED_DECLARATION_SCHEMA
        fields(
            envelope,
            {"schema", "entrypoint", "contract_schema", "value_schema", "intrinsic_policy"}
            | ({"ceiling_intent"} if derive_policy else set()),
        )
        if (
            schema not in {PREPARE_DECLARATION_SCHEMA, PREPARE_DERIVED_DECLARATION_SCHEMA}
            or envelope["contract_schema"] != PREPARED_CONTRACT_SCHEMA
            or envelope["value_schema"] != TASK_VALUE_SCHEMA
            or (derive_policy and envelope["ceiling_intent"] != DERIVE_CEILING_INTENT)
        ):
            raise ValueError("unsupported preparation request envelope")
        entrypoint = record(envelope["entrypoint"])
        fields(entrypoint, {"module", "qualname"})
        if any(
            type(value) is not str or not all(part.isidentifier() for part in value.split("."))
            for value in entrypoint.values()
        ):
            raise ValueError("preparation entrypoint must name a module and qualified declaration")
        if canonical_bytes(envelope["intrinsic_policy"]) != canonical_bytes(intrinsic_policy):
            raise ValueError("preparation request changed the host intrinsic policy")
        reference = self._capability.residue_ref(request.attempt_id, request.digest)
        if request.residue_ref != reference:
            raise ValueError("preparation image belongs to another context")
        initial = PreparationAttempt(
            request.attempt_id, request.digest, artifact_digest, "created", reference, residue_ref=reference
        )
        with self._locked(request.attempt_id):
            if self._path(request.attempt_id).exists():
                attempt = self.read(request.attempt_id)
                if attempt.artifact_digest != initial.artifact_digest or attempt.request_digest not in (
                    None,
                    initial.request_digest,
                ):
                    raise ValueError("preparation attempt identity reused for different inputs")
                if attempt.state not in {"image", "prepared"}:
                    raise PreparationAttemptError(attempt)
                if attempt.state == "prepared":
                    assert attempt.mechanism_result is not None
                    return admit_prepared_declaration(
                        attempt.mechanism_result.stdout,
                        intrinsic_policy=intrinsic_policy,
                        derive_policy=derive_policy,
                    )
                initial = replace(initial, image_cleanup=attempt.image_cleanup)
            self._write(initial)
            attempt = replace(initial, state="preparing")
            self._write(attempt)
            try:
                result = self._capability.prepare(request, cancellation=cancellation)
            except BaseException:
                self._write(
                    replace(
                        attempt, state="cleanup_pending", diagnostic="mechanism call interrupted; reconcile cleanup"
                    )
                )
                raise
            attempt = replace(attempt, mechanism_result=result)
            if result.cleanup.state != "clean":
                attempt = replace(attempt, state="cleanup_pending", diagnostic="mechanism cleanup remains pending")
            elif (
                result.outcome != "exited"
                or result.returncode != 0
                or (cancellation is not None and cancellation.cancelled)
            ):
                attempt = replace(
                    attempt,
                    state="refused",
                    residue_ref=None,
                    diagnostic=_refusal_hint(result.stderr),
                )
            else:
                try:
                    contract = admit_prepared_declaration(
                        result.stdout,
                        intrinsic_policy=intrinsic_policy,
                        derive_policy=derive_policy,
                    )
                except ValueError as error:
                    attempt = replace(attempt, state="refused", residue_ref=None, diagnostic=str(error)[:1024])
                else:
                    self._write(replace(attempt, state="prepared", residue_ref=None))
                    return contract
            self._write(attempt)
            raise PreparationAttemptError(attempt)

    def cleanup(self, attempt_id: str) -> PreparationAttempt:
        """Close owned staging after mechanism reconciliation; never promote failure to success."""
        with self._locked(attempt_id):
            attempt = self.read(attempt_id)
            if attempt.state == "closed":
                return attempt
            clean = attempt.state in {"image", "created"} or attempt.residue_ref is None
            if not clean:
                assert attempt.residue_ref is not None
                clean = self._capability.cleanup(attempt.residue_ref).state == "clean"
            result = None if attempt.mechanism_ref is None else self._capability.read_result(attempt.mechanism_ref)
            attempt = replace(
                attempt,
                mechanism_result=result if result is not None else attempt.mechanism_result,
                state="closed" if clean else "cleanup_pending",
                residue_ref=None if clean else attempt.residue_ref,
            )
            self._write(attempt)
            return attempt
