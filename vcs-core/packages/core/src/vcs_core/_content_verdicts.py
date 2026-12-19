"""Process-local record of verify-only content verdicts over immutable Git objects.

A verdict states that the content addressed by one exact object ID was fully
checked against its expected digests by this store instance. Git object IDs
are content addresses, so a verdict is a pure function of its key while the
object database is intact.

Re-checking the same object ID cannot close the window in which an object
file is corrupted after verification; it only moves that window. The
enforcement point for bytes is every byte-consuming read (image
materialization and anything that returns file bytes). Those reads never
consult this record: they re-read every object, libgit2 re-hashes it, and the
caller re-checks its SHA-256.

Scope rules:

- One record per ``SubstrateStore`` instance (``verdicts_for``). A store opened by
  another manager, a reopened workspace or a fresh process starts empty. A child made
  by ``fork()`` also starts with no verdicts and a fresh registry lock, even for a store
  object it inherited. That store still carries libgit2's in-memory cache of the commits
  and trees its repository already parsed; blobs are never cached, so consumed bytes are
  always re-read, and corruption of an already parsed commit or tree is found by a newly
  opened store.
- Only complete, successful verification is recorded. Failures always recur.
- A verdict never replaces ref, identity, parent, driver, evidence, custody,
  citation or expected-digest checks. Callers run those on every call.
- Decision D7: a store that has just built a structured revision records that tree's
  plan verdict at write time (``record_written_plan``) instead of reading every blob
  back. It does so only when the plan's entries are exactly those derived from the
  content it wrote and every planned path resolves in the new tree to the blob identity
  of the bytes it wrote (a SHA-1 over in-memory bytes, no object read). A storage fault
  after the write is found by the next byte-consuming read or by a fresh store.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

PLAN_ENTRIES = "prepared-revision-plan-entries"
IMAGE_ENTRIES = "file-image-entries"
# Value: frozenset of (sha256 hex, size) raw blobs that plan-entry validation checked
# at ``data/blobs/<sha256>`` in one exact tree. Recorded only beside a plan verdict.
VERIFIED_RAW_BLOBS = "verified-raw-blobs"
_KINDS = frozenset({PLAN_ENTRIES, IMAGE_ENTRIES, VERIFIED_RAW_BLOBS})
_DEFAULT_LIMIT = 512


class ContentVerdicts:
    """Bounded, thread-safe map of exact verdict keys owned by one store instance."""

    __slots__ = ("_entries", "_limit", "_lock")

    def __init__(self, limit: int = _DEFAULT_LIMIT) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("content verdict limit must be a positive integer")
        self._entries: OrderedDict[tuple[str, ...], object] = OrderedDict()
        self._limit = limit
        self._lock = threading.Lock()

    def contains(self, key: tuple[str, ...]) -> bool:
        """Return whether this exact key was recorded; never widens or normalizes the key."""
        _require_key(key)
        with self._lock:
            if key not in self._entries:
                return False
            self._entries.move_to_end(key)
            return True

    def get(self, key: tuple[str, ...]) -> object | None:
        """Return the value recorded with this exact key, or ``None`` when absent."""
        _require_key(key)
        with self._lock:
            if key not in self._entries:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def record(self, key: tuple[str, ...], value: object = True) -> None:
        """Record one completed verification, evicting the least recently used verdict."""
        _require_key(key)
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._limit:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_BY_STORE: WeakKeyDictionary[object, ContentVerdicts] = WeakKeyDictionary()
_BY_STORE_LOCK = threading.Lock()


def _forget_after_fork() -> None:
    """Start a forked child with no verdicts and a fresh registry lock, as a new process starts.

    Rebinding, rather than clearing, also discards any lock a vanished parent thread held.
    """
    global _BY_STORE, _BY_STORE_LOCK
    _BY_STORE = WeakKeyDictionary()
    _BY_STORE_LOCK = threading.Lock()


os.register_at_fork(after_in_child=_forget_after_fork)


def verdicts_for(store: object) -> ContentVerdicts:
    """Return the record owned by one store instance; it disappears with that instance."""
    with _BY_STORE_LOCK:
        verdicts = _BY_STORE.get(store)
        if verdicts is None:
            verdicts = _BY_STORE[store] = ContentVerdicts()
        return verdicts


def check_plan_entries(store: object, tree: Any, plan: Any, validate: Callable[[], None]) -> None:
    """Run ``validate`` unless this store already verified the plan entries of this exact tree.

    The prepared plan, payload and blobs are all read from ``tree``, so its OID is the whole
    key. After success, also record the raw blobs the plan proved, for derived image verdicts.
    """
    verdicts = verdicts_for(store)
    tree_oid = str(tree.id)
    if not verdicts.contains((PLAN_ENTRIES, tree_oid)):
        validate()
        verdicts.record((PLAN_ENTRIES, tree_oid))
    if verdicts.get((VERIFIED_RAW_BLOBS, tree_oid)) is None:
        verdicts.record((VERIFIED_RAW_BLOBS, tree_oid), verified_raw_blobs(plan.entries))


def record_written_plan(
    store: Any,
    tree: Any,
    plan: Any,
    written: tuple[dict[str, Any], ...],
    changes: Iterable[tuple[Any, ...]],
    draft: Any = None,
) -> bool:
    """Record the plan verdict for a tree this store instance just built from ``written`` (D7).

    ``written`` are the entries derived from the in-memory content that produced ``tree``;
    ``changes`` are the ``(path, bytes)`` file changes written at the tree root, and ``draft``
    the structured content whose root changes were written under its content root. Nothing
    is recorded unless the plan's entries equal ``written`` and every planned path resolves:
    a present entry to a blob whose object ID is that of the bytes written there, a deleted
    entry to nothing. Blob bytes are hashed in memory, never read back. When nothing is
    recorded, the ordinary read-back validation runs and reports the disagreement.
    """
    import pygit2

    from vcs_core._world_types import canonical_bytes

    if plan.entry_ordering == "sequence":
        same = [canonical_bytes(entry) for entry in plan.entries] == [canonical_bytes(entry) for entry in written]
    else:
        same = sorted(map(canonical_bytes, plan.entries)) == sorted(map(canonical_bytes, written))
    if not same:
        return False
    expected: dict[str, Any] = {}
    for path, data, *_mode in changes:
        if data is not None:
            expected[path] = pygit2.hash(data)
    if draft is not None:
        from vcs_core._revision_content import _structured_content_root_changes

        for path, data, *_mode in _structured_content_root_changes(draft):
            if data is not None:
                expected[f"{draft.content_root}/{path}"] = pygit2.hash(data)
    if not _planned_paths_resolve(store.repo, tree, plan.entries, expected):
        return False
    verdicts = verdicts_for(store)
    tree_oid = str(tree.id)
    verdicts.record((PLAN_ENTRIES, tree_oid))
    verdicts.record((VERIFIED_RAW_BLOBS, tree_oid), verified_raw_blobs(plan.entries))
    return True


def _planned_paths_resolve(repo: Any, tree: Any, entries: Iterable[dict[str, Any]], expected: dict[str, Any]) -> bool:
    """Present entries are blobs with the expected object ID; deleted entries are absent."""
    import pygit2

    missing = object()
    parents: dict[str, Any] = {"": tree}
    for entry in entries:
        path = entry.get("path")
        if type(path) is not str or not path:
            return False
        parent_path, _, leaf = path.rpartition("/")
        parent = parents.get(parent_path, missing)
        if parent is missing:
            try:
                item = tree[parent_path]
                parent = repo[item.id] if item.filemode == pygit2.GIT_FILEMODE_TREE else None
            except KeyError:
                parent = None
            parents[parent_path] = parent
        present = parent is not None and leaf in parent
        if entry.get("state", "present") == "deleted":
            if present:
                return False
        elif not present or parent[leaf].filemode != pygit2.GIT_FILEMODE_BLOB or parent[leaf].id != expected.get(path):
            return False
    return True


def verified_raw_blobs(entries: Iterable[dict[str, Any]]) -> frozenset[tuple[str, int]]:
    """Raw ``data/blobs/<sha256>`` plan entries whose planned digest names their own content."""
    prefix = "data/blobs/"
    verified: set[tuple[str, int]] = set()
    for entry in entries:
        path = entry.get("path")
        if entry.get("encoding") != "raw" or type(path) is not str or not path.startswith(prefix):
            continue
        sha = path[len(prefix) :]
        size = entry.get("size")
        if "/" not in sha and entry.get("payload_digest") == "sha256:" + sha and type(size) is int:
            verified.add((sha, size))
    return frozenset(verified)


def _require_key(key: tuple[str, ...]) -> None:
    if (
        type(key) is not tuple
        or len(key) < 2
        or key[0] not in _KINDS
        or any(type(part) is not str or not part for part in key)
    ):
        raise ValueError("content verdict keys are an exact kind plus non-empty object/digest strings")


__all__ = [
    "IMAGE_ENTRIES",
    "PLAN_ENTRIES",
    "VERIFIED_RAW_BLOBS",
    "ContentVerdicts",
    "check_plan_entries",
    "record_written_plan",
    "verdicts_for",
    "verified_raw_blobs",
]
