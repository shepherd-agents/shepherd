"""One captured world and exact revision custody for coherent multi-binding reads."""

from __future__ import annotations

import errno
import json
import re
import shutil
import tempfile
import threading
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self, overload

import pygit2

from vcs_core._errors import VcsCoreError
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core.store import GROUND_REF
from vcs_core.types import SelectedBindingRevision

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from vcs_core._file_image import FileImageManifest
    from vcs_core._image_request import StoredFileImage
    from vcs_core._shared_runtime_cache import SharedRuntimeLease
    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._world_storage_manager import WorldStorageManager
    from vcs_core._world_types import SubstrateHead
    from vcs_core.types import ScopeInfo


class BindingSnapshotCleanupError(VcsCoreError, RuntimeError):
    """Failed cleanup retains its exact live owner for retry; it grants no new reads."""

    def __init__(self, snapshot: BindingSnapshot) -> None:
        super().__init__("binding snapshot cleanup failed; retry via error.snapshot.close()")
        self.snapshot = snapshot


class ReadOnlyBindingSnapshot:
    """Selected facts from one captured world without pins, publication or materialization.

    The caller must keep installation read ownership through close. An unavailable
    revision is a failed read. Never fall back to a newer selection.
    """

    def __init__(self, manager: WorldStorageManager, world_oid: str | None, bindings: tuple[str, ...]) -> None:
        if (
            type(bindings) is not tuple
            or len(bindings) > 128
            or any(type(binding) is not str or not binding or len(binding.encode()) > 512 for binding in bindings)
            or len(set(bindings)) != len(bindings)
        ):
            raise ValueError("snapshot requires at most 128 distinct binding names")
        self._manager = manager
        self._world_oid = world_oid
        self._bindings = bindings
        self._heads: dict[str, SubstrateHead] = (
            {} if world_oid is None else manager.read_world(world_oid).snapshot.by_binding()
        )
        self._closed = False
        self._lock = threading.RLock()

    @property
    def world_oid(self) -> str | None:
        """The authority resolved at construction, including the empty-world case."""
        return self._world_oid

    @property
    def revisions(self) -> Mapping[str, SelectedBindingRevision | None]:
        """Return a fresh selected revision tree for every requested binding."""
        return {binding: self.read_selected(binding) for binding in self._bindings}

    def _require_open(self, binding: str) -> SubstrateHead | None:
        if self._closed:
            raise ValueError("binding snapshot is closed")
        if binding not in self._bindings:
            raise ValueError("binding was not requested by this snapshot")
        return self._heads.get(binding)

    def read_selected(self, binding: str) -> SelectedBindingRevision | None:
        """Read the captured selected head without consulting current authority."""
        with self._lock:
            selected = self._require_open(binding)
            if selected is None:
                return None
            return SelectedBindingRevision(
                binding,
                selected.store_id,
                selected.resource_id,
                selected.head,
                self._verified_store(selected.store_id, selected.resource_id, selected.head).read_revision_payload(
                    selected.head
                ),
            )

    def read_json_entry(self, binding: str, path: str) -> dict[str, object] | None:
        """Read an addressable fact under this snapshot's retained selected revision."""
        with self._lock:
            selected = self.read_selected(binding)
            if selected is None:
                return None
            return self._manager.store(selected.store_id).read_revision_json_entry(selected.head, path)

    def read_raw_entry(self, binding: str, path: str, *, maximum: int) -> bytes:
        """Read a bounded regular Git blob from the selected structured revision."""
        from vcs_core._raw_file_content import MAX_RAW_FILE_BYTES, file_path
        from vcs_core._stored_file_image import _bounded_blob

        file_path(path)
        if not path.startswith("data/") or type(maximum) is not int or not 0 <= maximum <= MAX_RAW_FILE_BYTES:
            raise ValueError("raw entry requires a bounded data path")
        with self._lock:
            selected = self._require_open(binding)
            if selected is None:
                raise ValueError("raw entry has no selected binding")
            store = self._manager.store(selected.store_id)
            if store.read_revision_metadata(selected.head).byte_authority != "structured-tree":
                raise ValueError("raw entry requires a structured revision")
            return _bounded_blob(store, selected.head, path, maximum)

    def _verified_store(self, store_id: str, resource_id: str, head: str) -> SubstrateStore:
        store = self._manager.store(store_id)
        if store.identity.resource_id != resource_id:
            raise ValueError("snapshot store identity changed")
        if store.read_revision_metadata(head).resource_id != resource_id:
            raise ValueError("revision belongs to another resource")
        return store

    def close(self) -> None:
        """Drop read access without touching the store."""
        with self._lock:
            self._closed = True

    def __enter__(self) -> Self:
        if self._closed:
            raise ValueError("binding snapshot is closed")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class BindingSnapshot(ReadOnlyBindingSnapshot):
    """Read ownership bound to one world; no publication or preparation authority.

    Values returned by reads are fresh trees. Closing releases only this reader's
    pins; durable world/artifact retention is unchanged. Lost readers leave pins
    retained until an explicit retention policy can reconcile them.
    """

    def __init__(self, manager: WorldStorageManager, world_oid: str | None, bindings: tuple[str, ...]) -> None:
        super().__init__(manager, world_oid, bindings)
        self._prefix = "refs/vcscore/readers/" + uuid.uuid4().hex
        self._pins: dict[tuple[str, str], str] = {}
        self._materializations: set[Path] = set()
        try:
            for binding in bindings:
                selected = self._heads.get(binding)
                if selected is not None:
                    self._retain(selected.store_id, selected.head)
        except BaseException as primary:
            try:
                self.close()
            except BaseException as cleanup:
                if isinstance(primary, (KeyboardInterrupt, SystemExit)):
                    interruption, secondary = primary, cleanup
                elif isinstance(cleanup, (KeyboardInterrupt, SystemExit)):
                    interruption, secondary = cleanup, primary
                else:
                    raise
                diagnostic = {
                    "phase": "binding_snapshot_acquisition",
                    "type": type(secondary).__name__,
                    "message": str(secondary),
                    "retry_owner": "error._vcscore_interrupted_snapshot",
                    "retry_action": "error._vcscore_interrupted_snapshot.close()",
                }
                interruption.__dict__["_vcscore_interrupted_snapshot"] = self
                interruption.__dict__["_vcscore_binding_snapshot_cleanup"] = diagnostic
                interruption.add_note("vcs-core snapshot cleanup: " + json.dumps(diagnostic, sort_keys=True))
                if interruption is primary:
                    raise primary from cleanup
                raise cleanup from primary
            raise

    def _retain(self, store_id: str, head: str) -> None:
        key = store_id, head
        repo = self._manager.store(store_id).repo
        if key in self._pins:
            existing = repo.references.get(self._pins[key])
            if existing is not None:
                if str(existing.target) != head:
                    raise ValueError("snapshot pin changed; refusing foreign retention")
                return
            self._pins.pop(key)
        ref = f"{self._prefix}/{head}"
        if ref in repo.references:
            raise ValueError("binding snapshot retention namespace already exists")
        # Record the exact intent before a durable write can lose its receipt. A failed
        # pre-write acquisition removes the intent so a later read can acquire it again.
        self._pins[key] = ref
        try:
            repo.create_reference(ref, pygit2.Oid(hex=head))
        except BaseException as primary:
            try:
                if ref not in repo.references:
                    self._pins.pop(key)
            except BaseException as observed:
                # The intent remains in the inventory when receipt reconciliation
                # itself fails. close() and a later read must re-check the exact ref.
                primary.__dict__["_vcscore_snapshot_receipt_observation"] = {
                    "phase": "snapshot_pin_receipt_observation",
                    "type": type(observed).__name__,
                    "message": str(observed),
                }
                raise primary from observed
            raise

    def read_revision(self, binding: str, head: str, store_id: str, resource_id: str) -> dict[str, object]:
        """Read an exact historical revision under the captured binding identity."""
        with self._lock:
            if type(head) is not str or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) is None:
                raise ValueError("snapshot requires an exact immutable revision OID")
            selected = self._require_open(binding)
            if selected is None or (selected.store_id, selected.resource_id) != (store_id, resource_id):
                raise ValueError("revision identity disagrees with the captured binding")
            return self._verified_store(store_id, resource_id, head).read_revision_payload(head)

    def _verified_store(self, store_id: str, resource_id: str, head: str) -> SubstrateStore:
        store = super()._verified_store(store_id, resource_id, head)
        self._retain(store_id, head)
        return store

    def read_images(self, binding: str, images: tuple[StoredFileImage, ...]) -> tuple[FileImageManifest, ...]:
        """Verify images carried by the selected revision's retained history.

        Stored coordinates describe content; they do not grant access to an
        arbitrary candidate.  The live snapshot supplies custody and confines
        every image read to the selected binding or one of its ancestors.
        """
        from vcs_core._stored_file_image import verify_image_entries

        with self._lock:
            manifests = self._image_manifests(binding, images)
            for image, manifest in zip(images, manifests, strict=True):
                verify_image_entries(self._manager, image, manifest)
            return manifests

    def _image_manifests(self, binding: str, images: tuple[StoredFileImage, ...]) -> tuple[FileImageManifest, ...]:
        """Check custody, retain the cited revision and re-read its manifests; no entry bytes."""
        from vcs_core._image_request import StoredFileImage
        from vcs_core._stored_file_image import read_manifest

        if (
            type(images) is not tuple
            or not 1 <= len(images) <= 2
            or any(type(image) is not StoredFileImage for image in images)
        ):
            raise ValueError("image read requires one or two exact stored image citations")
        with self._lock:
            selected = self._require_open(binding)
            if selected is None:
                raise ValueError("image read requires a selected binding revision")
            identity = (selected.store_id, selected.resource_id)
            if any((image.store_id, image.resource_id) != identity for image in images):
                raise PermissionError("image citation is outside the snapshot's selected binding")
            heads = {image.head for image in images}
            if len(heads) != 1:
                raise ValueError("one image read requires a single retained artifact revision")
            head = next(iter(heads))
            store = self._manager.store(selected.store_id)
            if head != selected.head:
                try:
                    retained = store.repo.descendant_of(pygit2.Oid(hex=selected.head), pygit2.Oid(hex=head))
                except (KeyError, pygit2.GitError):
                    retained = False
                if not retained:
                    raise PermissionError("image citation is outside the selected revision history")
            self._retain(selected.store_id, head)
            return tuple(read_manifest(self._manager, image) for image in images)

    @contextmanager
    def materialize_images(self, binding: str, images: tuple[StoredFileImage, ...]) -> Iterator[Path]:
        """Yield one private tree holding the given verified images; always remove it on exit.

        Prepared runs use ``materialize_split_images``; this serves reads such as a task's source.

        Materialization checks each entry's size and SHA-256 before writing it into
        this private root, and removes the root on any failure, so no separate
        verify-only pass precedes it.
        """
        from vcs_core._stored_file_image import materialize_image

        manifests = self._image_manifests(binding, images)
        root = Path(tempfile.mkdtemp(prefix="vcscore-selected-image-"))
        self._materializations.add(root)
        try:
            root.chmod(0o700)
            for image, manifest in zip(images, manifests, strict=True):
                materialize_image(self._manager, image, manifest, root)
            yield root
        finally:
            self._remove_materialization(root)

    @contextmanager
    def materialize_split_images(
        self,
        binding: str,
        runtime: StoredFileImage,
        task: StoredFileImage,
        *,
        prime: Callable[[Path], None],
    ) -> Iterator[tuple[SharedRuntimeLease, Path]]:
        """Lease a checked shared runtime and a fresh private task under one snapshot.

        Selected-history and exact image custody precede both filesystem reads.
        The shared cache repeats a consuming Git check on every acquisition.
        """
        from vcs_core._shared_runtime_cache import lease_shared_runtime
        from vcs_core._stored_file_image import materialize_image

        runtime_manifest, task_manifest = self._image_manifests(binding, (runtime, task))
        with lease_shared_runtime(self._manager, runtime, runtime_manifest, prime=prime) as runtime_lease:
            task_root = Path(tempfile.mkdtemp(prefix="vcscore-selected-task-"))
            self._materializations.add(task_root)
            interruption: KeyboardInterrupt | SystemExit | None = None
            try:
                task_root.chmod(0o700)
                materialize_image(self._manager, task, task_manifest, task_root)
                yield runtime_lease, task_root
            except (KeyboardInterrupt, SystemExit) as exc:
                interruption = exc
                raise
            finally:
                try:
                    self._remove_materialization(task_root)
                except BaseException as cleanup:
                    if interruption is None:
                        raise
                    diagnostic = {
                        "type": type(cleanup).__name__,
                        "message": str(cleanup),
                        "phase": "task_materialization_remove",
                        "root": str(task_root),
                        "retry_owner": "error._vcscore_interrupted_snapshot",
                        "retry_action": "error._vcscore_interrupted_snapshot.close()",
                    }
                    interruption.__dict__["_vcscore_interrupted_snapshot"] = self
                    interruption.__dict__["_vcscore_materialization_cleanup"] = diagnostic
                    interruption.add_note("vcs-core materialization cleanup: " + json.dumps(diagnostic, sort_keys=True))

    def _remove_materialization(self, root: Path) -> None:
        if root.exists():
            with trusted_host_file_io():
                shutil.rmtree(root)
        self._materializations.discard(root)

    def close(self) -> None:
        """Release exact owned reader pins; a failed release remains retryable."""
        with self._lock:
            self._closed = True
            try:
                for root in tuple(self._materializations):
                    self._remove_materialization(root)
                for (store_id, head), ref in tuple(self._pins.items()):
                    repo = self._manager.store(store_id).repo
                    with repo.transaction() as transaction:
                        transaction.lock_ref(ref)
                        current = repo.references.get(ref)
                        if current is not None:
                            if str(current.target) != head:
                                raise ValueError("snapshot pin changed; refusing foreign cleanup")
                            transaction.remove(ref)
                    # libgit2 leaves the UUID directory behind on deletion.
                    # Never remove siblings, the shared readers root or unrelated files.
                    try:
                        with trusted_host_file_io():
                            (Path(repo.path) / self._prefix).rmdir()
                    except OSError as exc:
                        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                            raise
                    del self._pins[store_id, head]
            except Exception as exc:
                raise BindingSnapshotCleanupError(self) from exc


class BindingSnapshotReader(ABC):
    """Read a coherent set of binding heads from a single published world."""

    @abstractmethod
    def _world_storage(self) -> WorldStorageManager: ...

    @staticmethod
    def _current_v2_world_oid(manager: WorldStorageManager, ref: str) -> str | None:
        if ref not in manager.world_store.repo.references:
            return None
        return str(manager.world_store.repo.references[ref].target)

    @staticmethod
    def _current_v2_workspace_heads(manager: WorldStorageManager, ref: str) -> tuple[str, ...]:
        return BindingSnapshotReader._current_v2_binding_heads(manager, ref, "workspace")

    @staticmethod
    def _current_v2_binding_heads(manager: WorldStorageManager, ref: str, binding: str) -> tuple[str, ...]:
        world_oid = BindingSnapshotReader._current_v2_world_oid(manager, ref)
        if world_oid is None:
            return ()
        world = manager.read_world(world_oid)
        try:
            return (world.snapshot.head_for(binding).head,)
        except KeyError:
            return ()

    def world_oid(self, scope: ScopeInfo | None = None) -> str | None:
        """Durable v2 world-commit OID for ``scope`` (ground when ``None``).

        The run-identity readback ("``run`` returns identity" —
        containment-and-carriers.md §5 step 12): read before a run for the
        input/rewind handle, after for the output identity. ``None`` before the
        first world publication on the ref. Identity *composition* stays
        run-internal (runtime-call-api.md §2 Group E).

        Ground reads are intentionally available before activation so
        query-only facades can inspect selected-world state without taking the
        session lock. Non-ground scope reads still require the caller to supply
        an explicit scope value.
        """
        target_ref = GROUND_REF if scope is None else scope.ref
        return BindingSnapshotReader._current_v2_world_oid(self._world_storage(), target_ref)

    @overload
    def read_binding_snapshot(
        self, bindings: tuple[str, ...], *, scope: ScopeInfo | None = None, retain: Literal[True] = True
    ) -> BindingSnapshot: ...

    @overload
    def read_binding_snapshot(
        self, bindings: tuple[str, ...], *, scope: ScopeInfo | None = None, retain: Literal[False]
    ) -> ReadOnlyBindingSnapshot: ...

    def read_binding_snapshot(
        self, bindings: tuple[str, ...], *, scope: ScopeInfo | None = None, retain: bool = True
    ) -> ReadOnlyBindingSnapshot:
        """Capture selected heads, pinning revisions unless inspecting under existing ownership."""
        access = getattr(self, "_access", None)
        if retain and access is not None:
            access.require_write()
        snapshot = BindingSnapshot if retain else ReadOnlyBindingSnapshot
        return snapshot(self._world_storage(), self.world_oid(scope), bindings)
