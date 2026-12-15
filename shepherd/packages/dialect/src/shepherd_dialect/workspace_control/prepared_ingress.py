"""Source-byte capture and synchronous use of the sole prepared registration owner."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from vcs_core.file_images import CapturedFileImage, capture_file_image

from shepherd_dialect.workspace_control.agent_spec import AgentSpec
from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.preparation_runtime import validate_task_import_names
from shepherd_dialect.workspace_control.prepared_source_paths import task_module_path
from shepherd_dialect.workspace_control.registration_records import (
    AGENT_REQUEST_SCHEMA,
    CEILING_INTENT_DERIVE,
    CEILING_INTENT_EXPLICIT,
    REQUEST_SCHEMA,
    UNSUPPORTED_PRODUCER,
    RegistrationRequest,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskVersion
    from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
    from shepherd_dialect.workspace_control.registration_records import RegistrationReceipt


class TaskRegistrationOutcomeError(TaskRegistrationError):
    """An operation needs inspection/recovery; candidate existence does not imply publication."""

    def __init__(
        self,
        operation_ref: str,
        *,
        receipt: RegistrationReceipt | None = None,
        candidate: PreparedTaskVersion | None = None,
        worker_refusal: bool = False,
    ) -> None:
        observed = None if receipt is None else receipt.to_json()
        outcome = "unobserved" if observed is None else observed["outcome"]
        self.cleanup_pending = None if observed is None else bool(observed["cleanup_pending"])
        if self.cleanup_pending:
            action = "cleanup pending. Resume this operation before submitting more work"
        elif outcome == "published":
            action = "read the published task version without resubmitting"
        elif worker_refusal and outcome == "refused":
            action = (
                "no task version published. Check syntax and imports against the managed CPython 3.12 worker "
                "(standard library and Shepherd task types only)"
            )
        elif outcome in {"refused", "cancelled", "conflict"}:
            action = "no task version published. Check the request before submitting a new operation"
        else:
            action = "inspect or resume this operation before resubmitting"
        super().__init__(f"prepared registration {operation_ref}: {outcome}. {action}")
        self.operation_ref = operation_ref
        self.receipt = receipt
        self.candidate = candidate


@dataclass(frozen=True)
class CapturedRegistrationSource:
    """Captured task image and its importable entrypoint identity."""

    image: CapturedFileImage
    module: str
    qualname: str


def capture_source_text(*, module: str, qualname: str, source_text: str) -> CapturedRegistrationSource:
    """Capture submitted text without importing, evaluating or compiling it in the host."""
    _dotted_name(module, "module")
    _dotted_name(qualname, "entrypoint")
    if type(source_text) is not str or not source_text or len(source_text.encode()) > 4 * 1024 * 1024:
        raise TaskRegistrationError("task source must be non-empty UTF-8 text within the image bound")
    relative = task_module_path(module)
    with tempfile.TemporaryDirectory(prefix="shepherd-task-capture-") as temporary:
        root = Path(temporary)
        destination = root / relative
        destination.parent.mkdir(parents=True)
        destination.write_bytes(source_text.encode("utf-8"))
        # Task identity must not depend on the submitting shell's umask.
        destination.chmod(0o644)
        for parent in destination.parents:
            if parent == root:
                break
            parent.chmod(0o755)
        return CapturedRegistrationSource(capture_file_image(root), module, qualname)


def capture_import_path(import_path: str) -> CapturedRegistrationSource:
    """Resolve an ordinary filesystem module without importing its package or task."""
    if type(import_path) is not str or import_path.count(":") != 1:
        raise TaskRegistrationError("task source must be a canonical 'module:qualname' import path")
    module, qualname = import_path.split(":", 1)
    _dotted_name(module, "module")
    _dotted_name(qualname, "entrypoint")
    relative = PurePosixPath(*module.split("."))
    matches: list[Path] = []
    for raw_root in sys.path:
        root = Path(raw_root or ".").resolve()
        for candidate in (root / relative.with_suffix(".py"), root / relative / "__init__.py"):
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(root) and resolved not in matches:
                matches.append(resolved)
    if len(matches) != 1:
        raise TaskRegistrationError(
            f"task module {module!r} must resolve to exactly one ordinary filesystem source file"
        )
    return capture_source_file(matches[0], qualname=qualname, module=module)


def capture_source_file(path: str | Path, *, qualname: str, module: str | None = None) -> CapturedRegistrationSource:
    """Read one bounded regular file by descriptor without newline conversion or imports."""
    source = Path(path)
    if source.suffix != ".py" or (module is None and source.stem == "__init__"):
        raise TaskRegistrationError("choose a named Python module file ending in .py")
    if module is None and not source.stem.isidentifier():
        raise TaskRegistrationError("explicit task file name must be a single Python identifier")
    module = source.stem if module is None else module
    _dotted_name(module, "module")
    _dotted_name(qualname, "entrypoint")
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 4 * 1024 * 1024:
                raise TaskRegistrationError("task source must be a non-empty regular file within the 4 MiB bound")
            raw = stream.read(before.st_size + 1)
            after = os.fstat(fd)
            if (
                len(raw) != before.st_size
                or before.st_ctime_ns != after.st_ctime_ns
                or not os.path.samestat(after, source.lstat())
            ):
                raise TaskRegistrationError("task source changed during capture")
            source_text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskRegistrationError(f"task module {module!r} is not readable UTF-8 source") from exc
    return capture_source_text(module=module, qualname=qualname, source_text=source_text)


def register_captured_source(
    owner: RegistrationPreparationOwner,
    captured: CapturedRegistrationSource | AgentSpec,
    *,
    task_id: str,
    base_version: str | None,
    may_default: str | None,
    declared_dependencies: Mapping[str, object],
    metadata: Mapping[str, object],
    produced_by_run: str | None,
    derived_from: tuple[str, ...],
    source_identity: str | None,
) -> PreparedTaskVersion:
    """Prepare and publish one captured source through the existing coordinator."""
    if produced_by_run is not None or source_identity is not None:
        raise TaskRegistrationError(UNSUPPORTED_PRODUCER)
    if may_default is not None and may_default not in {"ReadOnly", "ReadWrite"}:
        raise TaskRegistrationError("prepared registration supports ReadOnly or ReadWrite task authority")
    if isinstance(captured, AgentSpec):
        if type(captured) is not AgentSpec or captured.name != task_id or may_default is not None:
            raise TaskRegistrationError("agent name and permissions must come from the declaration")
        implementation: dict[str, object] = {"schema": AGENT_REQUEST_SCHEMA, "contract": captured.contract.to_json()}
    else:
        image = captured.image
        if owner.runtime is not None:
            try:
                validate_task_import_names(owner.runtime.manifest, image.manifest)
            except ValueError as exc:
                raise TaskRegistrationError(str(exc)) from exc
        implementation = {
            "schema": REQUEST_SCHEMA,
            "task_image": json.loads(image.manifest.canonical_bytes),
            "content": {blob.digest[7:]: base64.b64encode(blob.data).decode("ascii") for blob in image.blobs},
            "entrypoint": {"module": captured.module, "qualname": captured.qualname},
            "environment": {},
        }
    request = RegistrationRequest.from_json(
        {
            **implementation,
            "operation_id": uuid.uuid4().hex,
            "context_id": owner.publication.context_id,
            "expected_world_oid": owner.core.world_oid(),
            "task_id": task_id,
            "base_version": base_version,
            "intrinsic_policy": {} if may_default is None else {"may_default": may_default},
            "ceiling_intent": CEILING_INTENT_DERIVE if may_default is None else CEILING_INTENT_EXPLICIT,
            "declared_dependencies": dict(declared_dependencies),
            "provenance": {
                "produced_by_run": produced_by_run,
                "derived_from": list(derived_from) or None,
                "source_identity": source_identity,
            },
            "metadata": dict(metadata),
        }
    )
    try:
        existing = owner.identical_active(request)
    except ValueError as exc:
        raise TaskRegistrationError(str(exc)) from exc
    if existing is not None:
        return existing
    reference = owner.operation_reference(request)
    version = None
    receipt = None
    submitted = False
    try:
        owner.submit(request)
        submitted = True
        owner.prepare_candidate(reference)
        version = owner.read_candidate_version(reference)
        receipt = owner.publish_candidate(reference)
        observed = receipt.to_json()
        if observed["outcome"] != "published" or observed["cleanup_pending"]:
            raise TaskRegistrationOutcomeError(reference, receipt=receipt, candidate=version)
        return version
    except TaskRegistrationOutcomeError:
        raise
    except Exception as exc:
        # submit() also reads back the new journal. A lost reply can therefore
        # look just like a failed preflight until we check the durable identity.
        if not submitted and _admission_absent(owner, reference):
            raise TaskRegistrationError(str(exc)) from exc
        # Reading the exact journal is side-effect free. Never resume or infer publication
        # from a candidate, the selected version, or an earlier intermediate receipt.
        try:
            receipt = owner.inspect(reference, expected_request=request)
        except Exception as inspection_error:  # noqa: BLE001 - keep the original failure primary
            exc.add_note(f"Registration inspection failed for {reference}: {type(inspection_error).__name__}")
        from shepherd_dialect.workspace_control.preparation_attempts import PreparationAttemptError

        raise TaskRegistrationOutcomeError(
            reference, receipt=receipt, candidate=version, worker_refusal=isinstance(exc, PreparationAttemptError)
        ) from exc
    except BaseException as exc:
        if submitted or not _admission_absent(owner, reference):
            exc.add_note(f"Registration operation {reference}; inspect/resume this identity before resubmitting")
        raise


def _admission_absent(owner: RegistrationPreparationOwner, reference: str) -> bool:
    """Only a complete scan of open and terminal operations can prove non-admission."""
    try:
        operations = owner.publication.retained_operations()
    except Exception:  # noqa: BLE001 - journal unavailability leaves the outcome uncertain
        return False
    return all(operation.operation_ref != reference for operation in operations)


def _dotted_name(value: object, label: str) -> None:
    if type(value) is not str or not value or not all(part.isidentifier() for part in value.split(".")):
        raise TaskRegistrationError(f"task {label} must be a dotted Python identifier")


__all__ = [
    "CapturedRegistrationSource",
    "TaskRegistrationOutcomeError",
    "capture_import_path",
    "capture_source_file",
    "capture_source_text",
    "register_captured_source",
]
