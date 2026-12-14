"""Durable custody of a single preparation image materialization."""

from __future__ import annotations

import shutil
import threading
import weakref
from typing import TYPE_CHECKING, Any

from vcs_core._file_image import combine_file_images
from vcs_core._image_request import (
    PreparationImageCleanup,
    PreparationImageRequest,
    StoredFileImage,
    validate_image_owner,
)
from vcs_core._preparation_io import (
    claim_record,
    context_identity,
    control_lock,
    private_root,
    read_record,
    write_record,
)
from vcs_core._preparation_records import PreparationResult, owned_reference
from vcs_core._stored_file_image import image_store, materialize_image, pin_image, read_manifest, unpin_image

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from pathlib import Path

    from vcs_core._preparation_image import PreparationImageLease
    from vcs_core._preparation_records import PreparationPolicy
    from vcs_core._shared_runtime_cache import SharedRuntimeLease
    from vcs_core._world_storage_manager import WorldStorageManager


class ImageCustody:
    """Exact owned paths/refs; no worker paths, persisted Python objects or PID cleanup."""

    _live_lock = threading.Lock()
    _live: weakref.WeakValueDictionary[tuple[str, str], ImageCustody] = weakref.WeakValueDictionary()

    def __init__(
        self, manager: WorldStorageManager, policy: PreparationPolicy, request: PreparationImageRequest
    ) -> None:
        if type(request) is not PreparationImageRequest:
            raise ValueError("image custody requires an exact image request")
        self.context_id = context_identity(policy.staging_root)
        residue_ref = owned_reference("preparation-image", self.context_id, request.attempt_id)
        self.manager, self.policy, self.residue_ref = manager, policy, residue_ref
        self.request = request
        parent = private_root(policy.staging_root) / "images"
        if parent.is_symlink():
            raise ValueError("image control directory cannot redirect custody")
        self.directory = parent / residue_ref.rsplit(":", maxsplit=1)[-1]
        if self.directory.is_symlink():
            raise ValueError("image attempt directory cannot redirect custody")
        self.root = self.directory / "image"
        self.runtime_lease: SharedRuntimeLease | None = None
        self.runtime_context: AbstractContextManager[SharedRuntimeLease] | None = None
        self._runtime_lock = threading.Lock()

    def _read(self) -> dict[str, Any]:
        if context_identity(self.policy.staging_root) != self.context_id:
            raise ValueError("image preparation context changed after issuance")
        value = read_record(self.directory / "owner.json")
        validate_image_owner(value)
        if value.get("residue_ref") != self.residue_ref:
            raise ValueError("image custody correlation mismatch")
        if value["request_digest"] != self.request.digest:
            raise PermissionError("preparation attempt is already bound to another image request")
        if value["digest"] not in self.policy.image_digests:
            raise PermissionError("image custody is outside configured preparation permission")
        return value

    def exists(self) -> bool:
        """Read exact immutable ownership; absence never authorizes a later mutation."""
        if not (self.directory / "owner.json").exists():
            return False
        self._read()
        return True

    def read_cleanup(self) -> PreparationImageCleanup:
        """Observe the exact owner's sealed cleanup, without releasing custody."""
        if self.exists() and self._read()["state"] == "closed":
            return PreparationImageCleanup("clean")
        return PreparationImageCleanup("retry_required", self.residue_ref)

    def _pin(self, index: int) -> str:
        return f"refs/vcscore/preparation-images/{self.context_id}/{self.residue_ref.split(':')[-1]}/{index}"

    def _new_owner(self, digest: str, *, closed: bool) -> dict[str, Any]:
        return {
            "schema": "vcs_core.preparation_image_owner.v5",
            "residue_ref": self.residue_ref,
            "request_digest": self.request.digest,
            "attempt_id": self.request.attempt_id,
            "profile": self.request.profile,
            "images": [self.request.runtime_image.to_json(), self.request.task_image.to_json()],
            "digest": digest,
            "state": "closed" if closed else "creating",
            "hold": None,
            "close_requested": closed,
        }

    def acquire(self, attempt_id: str, request_digest: str, residue_ref: str) -> Path:
        if residue_ref != owned_reference("preparation", self.context_id, attempt_id, request_digest):
            raise ValueError("image acquisition belongs to another preparation context")
        with control_lock(self.directory, blocking=False) as locked:
            if not locked:
                raise ValueError("image custody is busy")
            value = self._read()
            if value["state"] != "ready" or value["close_requested"] or value["attempt_id"] != attempt_id:
                raise ValueError("image lease is closed, already used or belongs to another attempt")
            value.update(state="active", hold={"request_digest": request_digest, "residue_ref": residue_ref})
            write_record(self.directory / "owner.json", value)
            return self.root

    def release(self) -> None:
        with control_lock(self.directory) as _locked:
            value = self._read()
            if value["state"] == "closed":
                self._release_runtime()
                return
            if value["state"] != "active":
                raise ValueError("image has no matching active custody")
            value.update(state="used", hold=None)
            write_record(self.directory / "owner.json", value)
        # The process owner releases only after the independent supervisor has
        # reaped its child. Close the original cache lease here: later cleanup
        # may reconstruct a new ImageCustody object with no in-memory handle.
        self._release_runtime()
        if value["close_requested"]:
            self.cleanup()

    def _release_runtime(self) -> None:
        with self._runtime_lock:
            if self.runtime_context is not None:
                self.runtime_context.__exit__(None, None, None)
                self.runtime_context = None
                self.runtime_lease = None
        with self._live_lock:
            key = self.context_id, self.residue_ref
            if self._live.get(key) is self:
                self._live.pop(key, None)

    def _release_live_runtime(self) -> None:
        with self._live_lock:
            original = self._live.get((self.context_id, self.residue_ref))
        if original is not None:
            original._release_runtime()

    def cleanup(self) -> PreparationImageCleanup:
        """Close this exact attempt, including foreclosing an acquisition not yet made.

        The closed owner is the evidence: absence alone is never a clean observation.
        Acquisition publishes its owner under this lock before creating any resources.
        """
        pending = PreparationImageCleanup("retry_required", self.residue_ref)
        self.directory.parent.mkdir(mode=0o700, exist_ok=True)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        with control_lock(self.directory, blocking=False) as locked:
            if not locked:
                return pending
            owner = self.directory / "owner.json"
            if not owner.exists():
                images = (self.request.runtime_image, self.request.task_image)
                if self.root.exists() or self.root.is_symlink():
                    raise ValueError("missing image owner has unexplained materialization")
                for index, image in enumerate(images):
                    if image_store(self.manager, image).repo.references.get(self._pin(index)) is not None:
                        raise ValueError("missing image owner has unexplained transient pins")
                manifests = tuple(read_manifest(self.manager, image) for image in images)
                combined = combine_file_images(*manifests)
                if combined.ref.digest not in self.policy.image_digests:
                    raise PermissionError("image closure is outside configured preparation permission")
                claim_record(owner, self._new_owner(combined.ref.digest, closed=True))
            value = self._read()
            if value["state"] == "closed":
                self._release_live_runtime()
                return PreparationImageCleanup("clean")
            value["close_requested"] = True
            write_record(self.directory / "owner.json", value)
            if value["state"] == "active":
                hold = value["hold"]
                ref = hold["residue_ref"]
                receipt = self.policy.staging_root / ref.split(":")[-1] / "result.json"
                if not receipt.exists():
                    return pending
                result = PreparationResult.from_json(read_record(receipt))
                if result.residue_ref != ref or result.profile != self.request.profile:
                    raise ValueError("image cleanup process receipt correlation mismatch")
                if result.cleanup.state != "clean":
                    return pending
                # The trusted supervisor writes clean only after reaping its worker
                # and closing streams. It does not use the image after sealing.
            try:
                if self.root.is_symlink():
                    raise ValueError("image cleanup root cannot be a symlink")
                if self.root.exists():
                    from vcs_core._patch_manager import trusted_host_file_io

                    with trusted_host_file_io():
                        shutil.rmtree(self.root)
                for index, record in enumerate(value["images"]):
                    unpin_image(self.manager, StoredFileImage.from_json(record), self._pin(index))
            except OSError:
                return pending
            value.update(state="closed", hold=None)
            write_record(self.directory / "owner.json", value)
            self._release_live_runtime()
            return PreparationImageCleanup("clean")


def lease_stored_image(
    manager: WorldStorageManager,
    policy: PreparationPolicy,
    request: PreparationImageRequest,
    *,
    prime: Callable[[Path], None],
    cancelled: Callable[[], bool] | None = None,
) -> PreparationImageLease:
    """Pin both components, lease the shared runtime and write the private task root."""
    from vcs_core._preparation_image import _stored_image_lease
    from vcs_core._shared_runtime_cache import lease_shared_runtime

    if type(request) is not PreparationImageRequest:
        raise ValueError("image issuance requires an exact host request")
    images = (request.runtime_image, request.task_image)
    manifests = tuple(read_manifest(manager, image) for image in images)
    combined = combine_file_images(*manifests)
    if combined.ref.digest not in policy.image_digests:
        raise PermissionError("combined image is not authorized by bootstrap configuration")
    custody = ImageCustody(manager, policy, request)
    custody.directory.parent.mkdir(mode=0o700, exist_ok=True)
    custody.directory.mkdir(mode=0o700, exist_ok=True)
    try:
        with control_lock(custody.directory, blocking=False) as locked:
            if not locked:
                raise ValueError("image attempt is busy")
            value = custody._new_owner(combined.ref.digest, closed=False)
            owner = custody.directory / "owner.json"
            if owner.exists():
                custody._read()
                raise ValueError("image attempt already claimed; reconcile custody and use a new attempt")
            claim_record(owner, value)
            for index, image in enumerate(images):
                pin_image(manager, image, custody._pin(index))
            custody.root.mkdir(mode=0o755)
            custody.root.chmod(0o755)
            context = lease_shared_runtime(
                manager,
                request.runtime_image,
                manifests[0],
                prime=prime,
                cancelled=cancelled,
            )
            custody.runtime_lease = context.__enter__()
            custody.runtime_context = context
            materialize_image(manager, request.task_image, manifests[1], custody.root)
            value["state"] = "ready"
            write_record(owner, value)
            with custody._live_lock:
                custody._live[custody.context_id, custody.residue_ref] = custody
    except BaseException:
        custody._release_runtime()
        raise
    return _stored_image_lease(custody.root, combined.ref.digest, custody, request)
