"""Host-issued bounded preparation, independent of task/run execution authority."""

from __future__ import annotations

import base64
import hashlib
import platform
import subprocess
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from vcs_core._errors import VcsCoreError
from vcs_core._image_custody import ImageCustody
from vcs_core._image_request import PreparationImageCleanup, PreparationImageRequest
from vcs_core._preparation_io import (
    claim_record,
    context_identity,
    private_root,
    read_record,
    request_cancel,
    write_record,
)
from vcs_core._preparation_records import (
    PreparationCancellation,
    PreparationCleanup,
    PreparationLimits,
    PreparationPolicy,
    PreparationResult,
    owned_reference,
    reference_context,
)
from vcs_core._preparation_request import PreparationRequest

if TYPE_CHECKING:
    from vcs_core._preparation_bootstrap import _PreparationBinding
    from vcs_core._preparation_image import PreparationImageLease
    from vcs_core.vcscore import VcsCore

_ISSUER = object()


def _native_available(profile: str) -> bool:
    if profile == "linux-glibc-cpython312-nochild.v1":
        from vcs_core._preparation_linux import available

        return available()
    return sys.platform == "darwin" and platform.machine() == "arm64" and Path("/usr/bin/sandbox-exec").is_file()


def launch_component(path: str, task: Path, runtime: Path) -> Path:
    """The private task root owns the top-level ``task`` tree; the shared runtime owns the rest.

    ``_preparation_supervisor.py`` applies the same rule; it runs isolated from this package.
    """
    return task if path == "task" or path.startswith("task/") else runtime


def require_disjoint_worker_roots(task: Path, runtime: Path) -> None:
    """Refuse nested worker roots on every host; the Linux helper checks this too, the macOS profile does not.

    On both platforms the preparation profile grants read and execute on the runtime root and
    read only on the task root (Seatbelt ``process-exec``; Landlock ``EXECUTE``). A task root
    inside the runtime root would inherit execute; a runtime root inside the task root would let
    the task tree shadow runtime paths.
    """
    if task.is_symlink() or runtime.is_symlink():
        raise ValueError("worker roots must not be links")
    task_real, runtime_real = task.resolve(strict=True), runtime.resolve(strict=True)
    if task_real == runtime_real or task_real.is_relative_to(runtime_real) or runtime_real.is_relative_to(task_real):
        raise ValueError("worker task root and shared runtime root must be disjoint")


class PreparationCapability:
    """One configured bootstrap authority, with durable correlation and cleanup ownership."""

    def __init__(
        self,
        owner: VcsCore,
        policy: PreparationPolicy,
        image_request: PreparationImageRequest,
        *,
        issuer: object,
        registration: _PreparationBinding | None = None,
    ) -> None:
        if (
            issuer is not _ISSUER
            or type(policy) is not PreparationPolicy
            or type(image_request) is not PreparationImageRequest
            or policy.profile != image_request.profile
        ):
            raise PermissionError("preparation capability requires host configuration")
        self._owner = owner
        self._image_request = image_request
        self._registration = registration
        self._policy = policy
        self._root = policy.staging_root
        self._context_id = context_identity(self._root)
        self._holders: dict[str, PreparationImageLease] = {}
        self._supervisors: dict[str, subprocess.Popen[bytes]] = {}
        self._holder_lock = Lock()

    def _image_custody(self, owner: VcsCore) -> ImageCustody:
        """Preserve the issued request all the way into the resource owner."""
        if owner is not self._owner:
            raise PermissionError("image authority belongs to another workspace owner")
        self._storage()
        return ImageCustody(owner._world_storage(), self._policy, self._image_request)

    def _admit_image(self, owner: VcsCore, request: PreparationImageRequest) -> None:
        if request != self._image_request:
            raise PermissionError("image acquisition changed its bound request")
        self._image_custody(owner)
        if self._registration is not None:
            self._registration.admit(owner)

    def _storage(self) -> Path:
        if context_identity(self._root) != self._context_id:
            raise ValueError("preparation context changed after issuance")
        return private_root(self._root)

    def residue_ref(self, attempt_id: str, request_digest: str) -> str:
        """Issue opaque cleanup correlation for this context before launch or on readback."""
        self._storage()
        self._check_attempt(attempt_id)
        return owned_reference("preparation", self._context_id, attempt_id, request_digest)

    def image_residue_ref(self, attempt_id: str) -> str:
        """Issue image cleanup correlation before materialization, including failed acquisition."""
        self._storage()
        self._check_attempt(attempt_id)
        return owned_reference("preparation-image", self._context_id, attempt_id)

    def _check_attempt(self, attempt_id: str) -> None:
        if attempt_id != self._image_request.attempt_id:
            raise PermissionError("preparation authority belongs to another attempt")

    def _directory(self, residue_ref: str) -> Path:
        if reference_context("preparation", residue_ref) != self._context_id:
            raise ValueError("preparation residue belongs to another context")
        directory = self._storage() / residue_ref.rsplit(":", maxsplit=1)[-1]
        if directory.is_symlink():
            raise ValueError("preparation residue cannot redirect cleanup")
        return directory

    def _claim(self, request: PreparationRequest) -> bool:
        claims = self._storage() / "claims"
        claims.mkdir(mode=0o700, exist_ok=True)
        path = claims / hashlib.sha256(request.attempt_id.encode()).hexdigest()
        value = {"request_digest": request.digest, "residue_ref": request.residue_ref}
        return claim_record(path, value)

    def _release(self, residue_ref: str) -> bool:
        with self._holder_lock:
            supervisor = self._supervisors.get(residue_ref)
            if supervisor is not None:
                if supervisor.poll() is None:
                    return False
                self._supervisors.pop(residue_ref)
            image = self._holders.pop(residue_ref, None)
        if image is not None:
            image._release()
        return True

    def _process_owner(self, residue_ref: str) -> tuple[Path, PreparationLimits] | None:
        directory = self._directory(residue_ref)
        if not (directory / "owner.json").exists():
            return None
        owner = read_record(directory / "owner.json")
        if (
            set(owner) != {"schema", "attempt_id", "request_digest", "residue_ref", "image_request_digest", "limits"}
            or owner["schema"] != "vcs_core.preparation_owner.v1"
        ):
            raise ValueError("unsupported preparation owner record")
        if owner.get("residue_ref") != residue_ref or residue_ref != self.residue_ref(
            owner["attempt_id"], owner["request_digest"]
        ):
            raise ValueError("preparation receipt ownership mismatch")
        if owner["image_request_digest"] != self._image_request.digest:
            raise PermissionError("preparation attempt is already bound to another image request")
        if not self._image_custody(self._owner).exists():
            return None
        if type(owner["limits"]) is not dict or set(owner["limits"]) != set(asdict(PreparationLimits())):
            raise ValueError("invalid preparation owner limits")
        return directory, PreparationLimits(**owner["limits"])

    def read_result(self, residue_ref: str) -> PreparationResult | None:
        """Reopen an exact sealed receipt without acquiring an image or renewing admission."""
        owner = self._process_owner(residue_ref)
        if owner is None:
            return None
        directory, limits = owner
        if not (directory / "result.json").exists():
            return None
        result = PreparationResult.from_json(read_record(directory / "result.json"))
        if (
            result.residue_ref != residue_ref
            or result.cleanup.residue_ref not in (None, residue_ref)
            or result.profile != self._policy.profile
        ):
            raise ValueError("preparation receipt correlation mismatch")
        for stream in ("stdout", "stderr"):
            limit = getattr(limits, stream + "_bytes")
            count = getattr(result, stream + "_bytes")
            if count > limit + 1 or len(getattr(result, stream)) != min(count, limit):
                raise ValueError("preparation receipt violates its request bounds")
        return result

    def read_image_cleanup(self) -> PreparationImageCleanup:
        """Read exact image cleanup independently of process cleanup and live admission."""
        return self._image_custody(self._owner).read_cleanup()

    def _reconcile_result(self, residue_ref: str) -> PreparationResult | None:
        """Release local launch holders only on a mutating preparation/cleanup path."""
        result = self.read_result(residue_ref)
        if result is not None and result.cleanup.state == "clean" and not self._release(residue_ref):
            return replace(result, cleanup=PreparationCleanup("retry_required", residue_ref))
        return result

    def _empty(
        self, request: PreparationRequest, outcome: str, *, clean: bool, elapsed_ms: int = 0
    ) -> PreparationResult:
        return PreparationResult(
            request.attempt_id,
            request.digest,
            outcome,
            None,
            b"",
            b"",
            0,
            0,
            elapsed_ms,
            PreparationCleanup("clean" if clean else "retry_required", None if clean else request.residue_ref),
            request.residue_ref,
            profile=request.profile,
        )

    def prepare(
        self, request: PreparationRequest, *, cancellation: PreparationCancellation | None = None
    ) -> PreparationResult:
        """Launch once, or read the same attempt's receipt; never silently retry a worker."""
        if type(request) is not PreparationRequest or (
            cancellation is not None and type(cancellation) is not PreparationCancellation
        ):
            raise ValueError("preparation requires exact host request and cancellation records")
        if request.residue_ref != self.residue_ref(request.attempt_id, request.digest):
            raise ValueError("image lease belongs to another preparation context")
        if not self._image_custody(self._owner).exists():
            raise PermissionError("preparation requires its bound image custody")
        if request.image.image_request != self._image_request:
            raise PermissionError("preparation changed its bound image request")
        directory = self._directory(request.residue_ref)
        if not self._claim(request):
            return self._reconcile_result(request.residue_ref) or self._empty(
                request, "supervision_failed", clean=False
            )
        directory.mkdir(mode=0o700)
        write_record(
            directory / "owner.json",
            {
                "schema": "vcs_core.preparation_owner.v1",
                "attempt_id": request.attempt_id,
                "request_digest": request.digest,
                "residue_ref": request.residue_ref,
                "image_request_digest": self._image_request.digest,
                "limits": asdict(request.limits),
            },
        )
        permitted = (
            request.profile == self._policy.profile == request.image.profile
            and request.image.digest in self._policy.image_digests
            and all(value <= asdict(self._policy.limits)[key] for key, value in asdict(request.limits).items())
        )
        if self._registration is not None:
            try:
                self._registration.validate_request(request)
                self._registration.admit(self._owner)
            except (PermissionError, RuntimeError, ValueError, VcsCoreError):
                # Admission can change after the dialect journals its attempt.
                # No worker exists yet: retain a clean refusal, so reconciliation
                # cannot wait forever for a supervisor that was never launched.
                permitted = False
        if (
            not permitted
            or not _native_available(request.profile)
            or (cancellation is not None and cancellation.cancelled)
        ):
            result = self._empty(
                request, "cancelled" if cancellation is not None and cancellation.cancelled else "refused", clean=True
            )
            write_record(directory / "result.json", result.to_json())
            return result
        try:
            root = request.image._acquire(request.attempt_id, request.digest, request.residue_ref)
            runtime_root = request.image._runtime_root
            if runtime_root is None:
                raise ValueError("preparation requires a live shared runtime lease")
            with self._holder_lock:
                self._holders[request.residue_ref] = request.image
            if directory.is_relative_to(root) or directory.is_relative_to(runtime_root):
                raise ValueError("worker image cannot contain supervisor controls")
            require_disjoint_worker_roots(root, runtime_root)
            # Only the shared runtime may hold executables; the profile grants exec nowhere else.
            files: tuple[str, ...] = (request.interpreter,)
            if request.profile == "linux-glibc-cpython312-nochild.v1":
                from vcs_core._preparation_linux import CERTIFICATE, CERTIFICATE_DIRECTORY, LOADER

                files += (LOADER, CERTIFICATE)
                if not (runtime_root / CERTIFICATE_DIRECTORY).is_dir():
                    raise ValueError("Linux certificate directory is absent from image")
            for path in files:
                if not (runtime_root / path).is_file():
                    raise ValueError("preparation executable is absent from image")
            if not (launch_component(request.bootstrap, root, runtime_root) / request.bootstrap).is_file():
                raise ValueError("preparation bootstrap is absent from image")
            for path in request.import_paths:
                if not (launch_component(path, root, runtime_root) / path).is_dir():
                    raise ValueError("preparation directory is absent from image")
            if not (root / request.cwd).is_dir():
                raise ValueError("preparation directory is absent from image")
        except (OSError, ValueError):
            self._release(request.residue_ref)
            result = self._empty(request, "refused", clean=True)
            write_record(directory / "result.json", result.to_json())
            return result
        start = time.monotonic_ns()
        runtime_fd = request.image._runtime_lock_fd
        runtime_lock_path = request.image._runtime_lock_path
        config = {
            "attempt_id": request.attempt_id,
            "request_digest": request.digest,
            "residue_ref": request.residue_ref,
            "profile": request.profile,
            "root": str(root),
            "runtime_root": str(runtime_root),
            "runtime_lock_fd": runtime_fd,
            "runtime_lock_path": None if runtime_lock_path is None else str(runtime_lock_path),
            "interpreter": request.interpreter,
            "bootstrap": request.bootstrap,
            "import_paths": request.import_paths,
            "cwd": request.cwd,
            "environment": dict(request.environment),
            "stdin": base64.b64encode(request.stdin).decode("ascii"),
            "limits": asdict(request.limits),
            "start_ns": start,
        }
        try:
            write_record(directory / "launch.json", config)
            supervisor = Path(__file__).with_name("_preparation_supervisor.py")
            if runtime_fd is None or runtime_lock_path is None:
                raise ValueError("preparation requires a live shared runtime lock")
            pass_fds = (runtime_fd,)
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-B", str(supervisor), str(directory)],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                pass_fds=pass_fds,
                start_new_session=True,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
        except OSError:
            self._release(request.residue_ref)
            result = self._empty(request, "launch_failed", clean=True)
            write_record(directory / "result.json", result.to_json())
            return result
        assert process.stdin is not None
        with self._holder_lock:
            self._supervisors[request.residue_ref] = process
        try:
            deadline = start + (request.limits.wall_ms + request.limits.cleanup_ms + 1000) * 1_000_000
            while process.poll() is None and time.monotonic_ns() < deadline:
                if cancellation is not None and cancellation.cancelled:
                    request_cancel(directory)
                time.sleep(0.01)
            if process.poll() is None:
                request_cancel(directory)
                return self._empty(
                    request, "supervision_failed", clean=False, elapsed_ms=(time.monotonic_ns() - start) // 1_000_000
                )
            return self._reconcile_result(request.residue_ref) or self._empty(
                request, "supervision_failed", clean=False
            )
        finally:
            # EOF is the independent owner's lifetime signal, including KeyboardInterrupt.
            process.stdin.close()
            if process.poll() is None:
                request_cancel(directory)

    def cleanup(self, residue_ref: str) -> PreparationCleanup:
        """Reconcile exact owned receipts; never kill a process by a recorded PID."""
        owner = self._process_owner(residue_ref)
        if owner is None:
            return PreparationCleanup("retry_required", residue_ref)
        directory, _limits = owner
        request_cancel(directory)
        deadline = time.monotonic() + self._policy.limits.cleanup_ms / 1000
        while True:
            result = self._reconcile_result(residue_ref)
            if result is not None:
                return result.cleanup
            if time.monotonic() >= deadline:
                return PreparationCleanup("retry_required", residue_ref)
            time.sleep(0.01)


def issue_preparation_capability(
    owner: VcsCore, requested: PreparationPolicy, image_request: PreparationImageRequest
) -> PreparationCapability:
    """Only the exact workspace-configured bootstrap policy can issue a capability."""
    configured = owner._preparation_policy
    if configured is None or type(requested) is not PreparationPolicy or requested != configured:
        raise PermissionError("preparation is not enabled by this workspace's host configuration")
    return PreparationCapability(owner, configured, image_request, issuer=_ISSUER)


def admit_image(owner: VcsCore, request: PreparationImageRequest, authority: object) -> PreparationPolicy:
    """Refuse anything but an issued capability, admit its exact image request, return its policy."""
    if type(authority) is not PreparationCapability:
        raise PermissionError("image authority must be an issued capability")
    authority._admit_image(owner, request)
    return authority._policy
