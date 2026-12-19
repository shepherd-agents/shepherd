"""Structured revision content DTOs, including explicit bounded binary puts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._raw_file_content import validate_raw_files
from vcs_core._world_types import canonical_bytes, compact_json_bytes, load_canonical_json

if TYPE_CHECKING:
    from vcs_core._raw_file_content import RawFilePut


@dataclass(frozen=True)
class KeyedJsonPut:
    """One JSON object written at an addressable path inside a keyed tree.

    The payload must be an object. Read-back validation refuses a non-object record, and a
    store that records a write-time plan verdict (decision D7) never reads the record back,
    so the shape is refused here, before anything is written.
    """

    key: str
    path: str
    payload: dict[str, object]

    def __post_init__(self) -> None:
        if type(self.key) is not str or type(self.path) is not str:
            raise InvalidRepositoryStateError("keyed JSON put requires exact string key and path")
        if type(self.payload) is not dict:
            raise InvalidRepositoryStateError("keyed JSON put payload must be a JSON object")


@dataclass(frozen=True)
class KeyedJsonTreeDraft:
    """Addressable JSON-tree content for one logical substrate revision.

    ``payload`` on :class:`TransitionDraft` remains the small revision manifest
    written to ``revision.json``. This draft carries the changed keyed records
    under ``content_root``.
    """

    manifest: dict[str, object]
    base_head: str | None
    puts: tuple[KeyedJsonPut, ...]
    deletes: tuple[str, ...] = ()
    content_root: str = "data"
    raw_puts: tuple[RawFilePut, ...] = ()


RevisionContentDraft = KeyedJsonTreeDraft


@dataclass(frozen=True)
class _RevisionContentSnapshot:
    """Core-owned content at admission; no tree, authority or verification cache.

    JSON is retained as canonical bytes. Raw puts already contain exact immutable
    bytes and remain outside JSON, avoiding binary expansion or copying. Consumers
    receive fresh drafts, so neither caller inputs nor a decoded view can mutate
    this snapshot. It is operation-local data, never a persisted record format.
    """

    _metadata: bytes
    _raw_puts: tuple[RawFilePut, ...]

    @classmethod
    def capture(cls, content: KeyedJsonTreeDraft) -> _RevisionContentSnapshot:
        """Freeze validated driver content before any effectful planning work."""
        validate_raw_files(content.raw_puts, tuple(put.path for put in content.puts), content.deletes)
        metadata = canonical_bytes(
            {
                "manifest": content.manifest,
                "base_head": content.base_head,
                "content_root": content.content_root,
                "puts": [{"key": put.key, "path": put.path, "payload": put.payload} for put in content.puts],
                "deletes": list(content.deletes),
            }
        )
        return cls(metadata, content.raw_puts)

    def draft(self) -> KeyedJsonTreeDraft:
        """Return an isolated view for the unchanged draft validation/storage path."""
        data = load_canonical_json(self._metadata)
        return KeyedJsonTreeDraft(
            manifest=data["manifest"],
            base_head=data["base_head"],
            puts=tuple(KeyedJsonPut(**put) for put in data["puts"]),
            deletes=tuple(data["deletes"]),
            content_root=data["content_root"],
            raw_puts=self._raw_puts,
        )


@dataclass(frozen=True)
class _RevisionContentBuild:
    """One store's computed tree for an immutable input, never a verified-read verdict.

    The snapshot is part of the result, not a second caller-supplied input to match.
    Canonical descriptor bytes prevent a consumer from editing a subsequent view.
    Only the coordinator carries this private result across its internal phases.
    """

    snapshot: _RevisionContentSnapshot
    owner: object
    repository: object
    store_identity: object
    parents: tuple[str, ...]
    descriptor_bytes: bytes

    def draft(self) -> KeyedJsonTreeDraft:
        return self.snapshot.draft()

    def descriptor(
        self, owner: object, repository: object, identity: object, parents: tuple[str, ...]
    ) -> dict[str, object]:
        if owner is not self.owner or repository is not self.repository or identity != self.store_identity:
            raise InvalidRepositoryStateError("computed content belongs to a different store instance")
        if parents != self.parents:
            raise InvalidRepositoryStateError("computed content parents disagree with request")
        return load_canonical_json(self.descriptor_bytes)


_CoreRevisionContent = RevisionContentDraft | _RevisionContentSnapshot | _RevisionContentBuild


def _structured_content_root_changes(
    content: KeyedJsonTreeDraft,
) -> list[tuple[str, bytes | None] | tuple[str, bytes | None, int]]:
    changes: list[tuple[str, bytes | None] | tuple[str, bytes | None, int]] = []
    for item in content.puts:
        changes.append((item.path, compact_json_bytes(item.payload)))
    for raw_item in content.raw_puts:
        changes.append((raw_item.path, raw_item.data))
    for path in content.deletes:
        changes.append((path, None))
    return changes
