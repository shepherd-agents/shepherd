"""Source-byte capture and synchronous use of the sole prepared registration owner."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from vcs_core.file_images import CapturedFileImage, capture_file_image

from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.preparation_runtime import validate_task_import_names
from shepherd_dialect.workspace_control.prepared_source_paths import task_module_path
from shepherd_dialect.workspace_control.registration_records import (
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
    ) -> None:
        observed = None if receipt is None else receipt.to_json()
        outcome = "unobserved" if observed is None else observed["outcome"]
        self.cleanup_pending = None if observed is None else bool(observed["cleanup_pending"])
        if self.cleanup_pending:
            action = "cleanup pending. Resume this operation before submitting more work"
        elif outcome == "published":
            action = "read the published task version without resubmitting"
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
        destination.write_text(source_text, encoding="utf-8")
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
    try:
        source_text = matches[0].read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskRegistrationError(f"task module {module!r} is not readable UTF-8 source") from exc
    return capture_source_text(module=module, qualname=qualname, source_text=source_text)


def register_captured_source(
    owner: RegistrationPreparationOwner,
    captured: CapturedRegistrationSource,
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
    image = captured.image
    if owner.runtime is not None:
        try:
            validate_task_import_names(owner.runtime.manifest, image.manifest)
        except ValueError as exc:
            raise TaskRegistrationError(str(exc)) from exc
    request = RegistrationRequest.from_json(
        {
            "schema": REQUEST_SCHEMA,
            "operation_id": uuid.uuid4().hex,
            "context_id": owner.publication.context_id,
            "expected_world_oid": owner.core.world_oid(),
            "task_id": task_id,
            "base_version": base_version,
            "task_image": json.loads(image.manifest.canonical_bytes),
            "content": {blob.digest[7:]: base64.b64encode(blob.data).decode("ascii") for blob in image.blobs},
            "entrypoint": {"module": captured.module, "qualname": captured.qualname},
            "environment": {},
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
    reference = owner.operation_reference(request)
    version = None
    receipt = None
    try:
        owner.submit(request)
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
        # Reading the exact journal is side-effect free. Never resume or infer publication
        # from a candidate, the selected version, or an earlier intermediate receipt.
        try:
            receipt = owner.inspect(reference, expected_request=request)
        except Exception as inspection_error:  # noqa: BLE001 - keep the original failure primary
            exc.add_note(f"Registration inspection failed for {reference}: {type(inspection_error).__name__}")
        raise TaskRegistrationOutcomeError(reference, receipt=receipt, candidate=version) from exc
    except BaseException as exc:
        exc.add_note(f"Registration operation {reference}; inspect/resume this identity before resubmitting")
        raise


def _dotted_name(value: object, label: str) -> None:
    if type(value) is not str or not value or not all(part.isidentifier() for part in value.split(".")):
        raise TaskRegistrationError(f"task {label} must be a dotted Python identifier")


__all__ = [
    "CapturedRegistrationSource",
    "TaskRegistrationOutcomeError",
    "capture_import_path",
    "capture_source_text",
    "register_captured_source",
]
