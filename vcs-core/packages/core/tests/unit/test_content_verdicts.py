# under-test: vcs_core._content_verdicts
"""Exact-key, bounded, success-only verdict records owned by one store instance."""

from __future__ import annotations

import gc
import hashlib
import os
import signal
import threading
import warnings
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pygit2
import pytest
import vcs_core._content_verdicts as content_verdicts
from vcs_core._content_verdicts import (
    IMAGE_ENTRIES,
    PLAN_ENTRIES,
    VERIFIED_RAW_BLOBS,
    ContentVerdicts,
    check_plan_entries,
    record_written_plan,
    verdicts_for,
    verified_raw_blobs,
)

if TYPE_CHECKING:
    from pathlib import Path

TREE = "a" * 40
PLAN = "sha256:" + "b" * 64


def test_keys_are_exact_and_values_are_retained() -> None:
    verdicts = ContentVerdicts()
    key = (PLAN_ENTRIES, TREE, PLAN)
    assert not verdicts.contains(key)
    assert verdicts.get(key) is None
    verdicts.record(key)
    assert verdicts.contains(key)
    assert not verdicts.contains((PLAN_ENTRIES, TREE, "sha256:" + "c" * 64))
    assert not verdicts.contains((PLAN_ENTRIES, "d" * 40, PLAN))
    assert not verdicts.contains((IMAGE_ENTRIES, TREE, PLAN))
    blobs = frozenset({("e" * 64, 3)})
    verdicts.record((VERIFIED_RAW_BLOBS, TREE), blobs)
    assert verdicts.get((VERIFIED_RAW_BLOBS, TREE)) is blobs
    assert len(verdicts) == 2


@pytest.mark.parametrize(
    "key",
    [
        [PLAN_ENTRIES, TREE, PLAN],
        ("unknown-kind", TREE, PLAN),
        (PLAN_ENTRIES,),
        (PLAN_ENTRIES, TREE, ""),
        (PLAN_ENTRIES, TREE, 1),
    ],
)
def test_malformed_keys_refuse(key: object) -> None:
    verdicts = ContentVerdicts()
    with pytest.raises(ValueError, match="content verdict keys"):
        verdicts.contains(key)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="content verdict keys"):
        verdicts.record(key)  # type: ignore[arg-type]


def test_least_recently_used_verdict_is_evicted_at_the_bound() -> None:
    verdicts = ContentVerdicts(limit=2)
    first, second, third = ((IMAGE_ENTRIES, name * 40, PLAN) for name in "abc")
    verdicts.record(first)
    verdicts.record(second)
    assert verdicts.contains(first)
    verdicts.record(third)
    assert len(verdicts) == 2
    assert verdicts.contains(first)
    assert verdicts.contains(third)
    assert not verdicts.contains(second)


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_limit_must_be_a_positive_integer(limit: object) -> None:
    with pytest.raises(ValueError, match="positive integer"):
        ContentVerdicts(limit)  # type: ignore[arg-type]


class _Store:
    """Stand-in for one substrate store instance."""


def test_each_store_instance_owns_its_record_until_it_is_released() -> None:
    first, second = _Store(), _Store()
    assert verdicts_for(first) is verdicts_for(first)
    assert verdicts_for(first) is not verdicts_for(second)
    verdicts_for(first).record((IMAGE_ENTRIES, TREE, PLAN))
    assert not verdicts_for(second).contains((IMAGE_ENTRIES, TREE, PLAN))
    del first
    gc.collect()
    assert verdicts_for(_Store()).get((IMAGE_ENTRIES, TREE, PLAN)) is None


def test_plan_entries_are_validated_once_per_tree_and_failures_recur() -> None:
    store = _Store()
    sha = "e" * 64
    plan = SimpleNamespace(
        entries=[{"path": f"data/blobs/{sha}", "encoding": "raw", "payload_digest": f"sha256:{sha}", "size": 4}]
    )
    calls = []

    def refuse() -> None:
        calls.append("refused")
        raise ValueError("damaged")

    for _attempt in range(2):
        with pytest.raises(ValueError, match="damaged"):
            check_plan_entries(store, SimpleNamespace(id=TREE), plan, refuse)
    assert calls == ["refused", "refused"]
    assert verdicts_for(store).get((VERIFIED_RAW_BLOBS, TREE)) is None

    check_plan_entries(store, SimpleNamespace(id=TREE), plan, lambda: calls.append("validated"))
    check_plan_entries(store, SimpleNamespace(id=TREE), plan, lambda: calls.append("validated"))
    assert calls == ["refused", "refused", "validated"]
    assert verdicts_for(store).get((VERIFIED_RAW_BLOBS, TREE)) == frozenset({(sha, 4)})
    check_plan_entries(store, SimpleNamespace(id="f" * 40), plan, lambda: calls.append("other tree"))
    assert calls[-1] == "other tree"


def test_verified_raw_blobs_keep_only_self_naming_blob_entries() -> None:
    sha = "a" * 64
    other = "b" * 64
    nested = f"data/blobs/{other}/nested"
    entries = [
        {"path": f"data/blobs/{sha}", "encoding": "raw", "payload_digest": f"sha256:{sha}", "size": 3},
        {"path": f"data/blobs/{other}", "encoding": "raw", "payload_digest": f"sha256:{sha}", "size": 3},
        {"path": nested, "encoding": "raw", "payload_digest": f"sha256:{other}/nested", "size": 1},
        {"path": f"elsewhere/{other}", "encoding": "raw", "payload_digest": f"sha256:{other}", "size": 1},
        {"path": f"data/blobs/{other}", "payload_digest": f"sha256:{other}"},
        {"path": f"data/blobs/{other}", "encoding": "raw", "payload_digest": f"sha256:{other}", "size": "1"},
        {"path": f"data/blobs/{other}", "encoding": "raw", "payload_digest": f"sha256:{other}", "size": True},
    ]
    assert verified_raw_blobs(entries) == frozenset({(sha, 3)})


def _written_revision(
    tmp_path: Path,
) -> tuple[SimpleNamespace, pygit2.Tree, tuple[dict[str, object], ...], tuple[tuple[str, bytes], ...]]:
    """A real tree with one JSON entry and one self-named raw blob, as a structured build writes."""
    repo = pygit2.init_repository(str(tmp_path / "store"), bare=True)
    raw = b"runtime bytes"
    sha = hashlib.sha256(raw).hexdigest()
    blobs = repo.TreeBuilder()
    blobs.insert(sha, repo.create_blob(raw), pygit2.GIT_FILEMODE_BLOB)
    data = repo.TreeBuilder()
    data.insert("blobs", blobs.write(), pygit2.GIT_FILEMODE_TREE)
    root = repo.TreeBuilder()
    root.insert("revision.json", repo.create_blob(b"{}"), pygit2.GIT_FILEMODE_BLOB)
    root.insert("data", data.write(), pygit2.GIT_FILEMODE_TREE)
    tree = repo[root.write()]
    assert isinstance(tree, pygit2.Tree)
    entries = (
        {"path": "revision.json", "payload_digest": "sha256:" + "0" * 64},
        {"path": f"data/blobs/{sha}", "payload_digest": f"sha256:{sha}", "encoding": "raw", "size": len(raw)},
        {"path": "data/blobs/removed", "state": "deleted"},
    )
    store = _Store()
    store.repo = repo  # type: ignore[attr-defined]
    changes = (("revision.json", b"{}"), (f"data/blobs/{sha}", raw))
    return store, tree, entries, changes


def test_written_plan_verdict_is_recorded_for_matching_entries_and_paths(tmp_path: Path) -> None:
    store, tree, entries, changes = _written_revision(tmp_path)
    plan = SimpleNamespace(entries=tuple(reversed(entries)), entry_ordering="set")
    assert record_written_plan(store, tree, plan, entries, changes)
    verdicts = verdicts_for(store)
    assert verdicts.contains((PLAN_ENTRIES, str(tree.id)))
    raw = entries[1]
    assert verdicts.get((VERIFIED_RAW_BLOBS, str(tree.id))) == frozenset({(str(raw["path"])[11:], raw["size"])})
    calls: list[str] = []
    check_plan_entries(store, tree, plan, lambda: calls.append("read back"))
    assert calls == [], "the write-time verdict replaces the read-back in this store instance"
    check_plan_entries(_Store(), tree, plan, lambda: calls.append("read back"))
    assert calls == ["read back"], "another store instance still reads back"


@pytest.mark.parametrize(
    "change",
    [
        "entry-digest",
        "extra-entry",
        "missing-entry",
        "absent-path",
        "deleted-but-present",
        "tree-not-blob",
        "sequence-order",
        "blob-bytes",
        "unwritten-path",
    ],
)
def test_written_plan_verdict_is_withheld_on_any_disagreement(tmp_path: Path, change: str) -> None:
    store, tree, entries, changes = _written_revision(tmp_path)
    planned = list(entries)
    ordering = "set"
    if change == "blob-bytes":
        # The tree holds other bytes than the store meant to write at the planned path.
        changes = (changes[0], (changes[1][0], b"runtime byteS"))
    elif change == "unwritten-path":
        changes = (changes[0],)
    if change == "entry-digest":
        planned[1] = {**planned[1], "payload_digest": "sha256:" + "1" * 64}
    elif change == "extra-entry":
        planned.append({"path": "revision.json", "payload_digest": "sha256:" + "2" * 64})
    elif change == "missing-entry":
        planned.pop(0)
    written = tuple(planned) if change in {"absent-path", "deleted-but-present", "tree-not-blob"} else entries
    if change == "absent-path":
        planned[0] = {**planned[0], "path": "missing.json"}
        written = tuple(planned)
    elif change == "deleted-but-present":
        planned[2] = {"path": "revision.json", "state": "deleted"}
        written = tuple(planned)
    elif change == "tree-not-blob":
        planned[0] = {**planned[0], "path": "data/blobs"}
        written = tuple(planned)
    elif change == "sequence-order":
        ordering = "sequence"
        planned.reverse()
    plan = SimpleNamespace(entries=tuple(planned), entry_ordering=ordering)
    assert not record_written_plan(store, tree, plan, written, changes)
    assert not verdicts_for(store).contains((PLAN_ENTRIES, str(tree.id)))
    assert verdicts_for(store).get((VERIFIED_RAW_BLOBS, str(tree.id))) is None


def test_a_forked_child_starts_with_no_verdicts_and_a_usable_registry() -> None:
    """A child made by fork is a fresh process, even while another parent thread held the registry lock."""
    store = _Store()
    verdicts_for(store).record((PLAN_ENTRIES, TREE))
    held, release = threading.Event(), threading.Event()

    def hold_registry() -> None:
        with content_verdicts._BY_STORE_LOCK:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_registry)
    holder.start()
    assert held.wait(10)
    read_fd, write_fd = os.pipe()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # this process is deliberately multi-threaded
            child = os.fork()
        if child == 0:
            try:
                signal.alarm(10)  # a registry lock inherited from the holder thread would hang here
                result = f"{len(verdicts_for(store))}:{verdicts_for(store).contains((PLAN_ENTRIES, TREE))}"
                os.write(write_fd, result.encode())
            finally:
                os._exit(0)
    finally:
        release.set()
        holder.join()
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as stream:
        result = stream.read().decode()
    _pid, status = os.waitpid(child, 0)
    assert status == 0, f"forked child exited with status {status}"
    assert result == "0:False"
    assert verdicts_for(store).contains((PLAN_ENTRIES, TREE)), "the parent keeps its own record"
