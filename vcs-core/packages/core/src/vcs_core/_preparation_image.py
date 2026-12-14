"""Opaque preparation image custody; verified stored-image materializations only."""

from __future__ import annotations

import hashlib
import stat
from threading import Lock
from typing import TYPE_CHECKING

from vcs_core._file_image import FileImageManifest
from vcs_core._preparation_records import require_digest

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core._image_custody import ImageCustody
    from vcs_core._image_request import PreparationImageCleanup, PreparationImageRequest

_ISSUER = object()


def image_inventory(root: Path) -> dict[str, dict[str, object]]:
    """Verify the owned materialization without following links or invoking user code."""
    entries: dict[str, dict[str, object]] = {}
    paths = [root]
    while paths:
        path = paths.pop()
        info = path.lstat()
        relative = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries[relative] = {"kind": "directory", "mode": stat.S_IMODE(info.st_mode)}
            paths.extend(path.iterdir())
        elif stat.S_ISREG(info.st_mode):
            entries[relative] = {
                "kind": "file",
                "mode": stat.S_IMODE(info.st_mode),
                "size": info.st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        else:
            raise ValueError("preparation images contain only directories and regular files")
    return entries


class PreparationImageLease:
    """An issued image identity with deferred close while a worker holds it.

    Issuance verifies stored content. Every lease retains its exact component
    citations and durable custody; test producers use the same lifecycle.
    """

    def __init__(
        self,
        root: Path,
        image_digest: str,
        *,
        issuer: object,
        custody: ImageCustody,
        request: PreparationImageRequest,
    ) -> None:
        if issuer is not _ISSUER:
            raise PermissionError("image leases require a host issuer")
        require_digest(image_digest)
        self._custody, self._request = custody, request
        self._root = root
        self._digest = image_digest
        self._lock = Lock()

    @property
    def digest(self) -> str:
        return self._digest

    @property
    def profile(self) -> str:
        return self._request.profile

    @property
    def image_request(self) -> PreparationImageRequest:
        return self._request

    @property
    def residue_ref(self) -> str:
        return self._custody.residue_ref

    @property
    def _runtime_root(self) -> Path | None:
        held = self._custody.runtime_lease
        return None if held is None else held.root

    @property
    def _runtime_lock_fd(self) -> int | None:
        held = self._custody.runtime_lease
        return None if held is None else held.lock_fd

    @property
    def _runtime_lock_path(self) -> Path | None:
        held = self._custody.runtime_lease
        return None if held is None else held.lock_path

    @property
    def _context_id(self) -> str:
        return self._custody.context_id

    def close(self) -> PreparationImageCleanup:
        """Request release; durable custody retains the image until its holder is clean."""
        with self._lock:
            return self._custody.cleanup()

    def _acquire(self, attempt_id: str, request_digest: str, residue_ref: str) -> Path:
        with self._lock:
            self._custody.acquire(attempt_id, request_digest, residue_ref)
            try:
                from vcs_core._shared_runtime_cache import check_runtime_unchanged

                held = self._custody.runtime_lease
                if held is None:
                    raise ValueError("shared preparation runtime lease is absent")
                # The shared lock has been held since acquisition verified the tree (D6).
                check_runtime_unchanged(held)
                inventory = image_inventory(self._root)
                observed = FileImageManifest.from_entries(
                    [{"path": path, **entry} for path, entry in sorted(inventory.items())]
                ).ref.digest
                if observed != self._request.task_image.ref.digest:
                    raise ValueError("preparation task image changed after lease issuance")
            except BaseException:
                self._custody.release()
                raise
            return self._root

    def _release(self) -> None:
        with self._lock:
            self._custody.release()


def _stored_image_lease(
    root: Path, image_digest: str, custody: ImageCustody, request: PreparationImageRequest
) -> PreparationImageLease:
    return PreparationImageLease(root, image_digest, issuer=_ISSUER, custody=custody, request=request)
