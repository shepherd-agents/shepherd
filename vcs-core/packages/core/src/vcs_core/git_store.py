"""Low-level pygit2 helpers for tree building and commit inspection.

This module, store.py, and internal projection storage own pygit2 use.
All functions return library types, never pygit2 types.

## Loose-object dirent recovery

`.vcscore` is expected to live on a coherent local filesystem. On
filesystems with a weakly-coherent guest-side metadata cache (Podman
machine virtiofs on macOS, 9p, some NFS configurations), the dirent for
a freshly-written loose object can be invisible to the next stat from
the same process for a few milliseconds. Consumer operations
(``TreeBuilder.insert``, ``Repository.create_commit``, ``references.create``,
``references[ref].set_target``) then fail with a libgit2 ENOENT-shaped
error.

The helpers below recover from this case with a single ``os.listdir`` of
the object's parent directory, which forces a virtiofsd round-trip and
flushes the stale dirent. This is deterministic (validated in
``spikes/260426-libgit2-virtiofs/``) and ~14x cheaper than the previous
sleep-retry approach. Healthy filesystems never hit the recovery path
because the first attempt succeeds.

This is belt-and-braces for unsupported-but-encountered deployments. A
non-zero ``loose_object_recovery_count()`` after the harness fix and on
the supported deployment matrix indicates a coherency-weak filesystem
under ``.vcscore`` and should be investigated.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pygit2

from vcs_core._errors import InvalidRepositoryStateError, UnsupportedOverlayEntryError
from vcs_core._pygit2_helpers import (
    lookup_path,
    require_object,
    require_tree,
    tree_entry_filemode,
    tree_entry_id,
)
from vcs_core.types import FileChange, WorkspaceChange, normalize_git_filemode

if TYPE_CHECKING:
    from collections.abc import Sequence

_logger = logging.getLogger(__name__)

_recovery_counter: dict[str, int] = defaultdict(int)


def loose_object_recovery_count() -> dict[str, int]:
    """Return a snapshot of how often the dirent-cache recovery has fired, by context."""
    return dict(_recovery_counter)


def reset_loose_object_recovery_counter() -> None:
    """Clear the recovery counter. Test-only entry point."""
    _recovery_counter.clear()


def _refresh_loose_object_dirent(repo: pygit2.Repository, oid: pygit2.Oid, *, context: str) -> None:
    """Force a parent-directory readdir to flush a stale dirent for ``oid``.

    Increments the recovery counter and emits a debug log entry so operators
    can observe when this fires.
    """
    _recovery_counter[context] += 1
    _logger.debug("loose-object dirent recovery: context=%s oid=%s", context, oid)
    parent = Path(repo.path) / "objects" / str(oid)[:2]
    # Force a full readdir to flush a stale virtiofs dirent cache. Consume the
    # iterator so the syscall actually completes (lazy iterdir would not).
    with contextlib.suppress(OSError):
        for _ in parent.iterdir():
            pass


def insert_tree_entry(
    repo: pygit2.Repository,
    tb: pygit2.TreeBuilder,
    path: str,
    oid: pygit2.Oid,
    mode: int,
) -> None:
    """Insert a tree entry; recover once from a stale loose-object dirent."""
    try:
        tb.insert(path, oid, mode)
        return
    except pygit2.GitError as exc:
        original = exc
    _refresh_loose_object_dirent(repo, oid, context=f"tree entry {path!r}")
    try:
        tb.insert(path, oid, mode)
    except pygit2.GitError as inner:
        msg = f"Git object {oid} not visible while inserting tree entry {path!r}: {inner}"
        raise pygit2.GitError(msg) from original


def create_or_update_reference(
    repo: pygit2.Repository,
    ref: str,
    oid: pygit2.Oid,
    *,
    force: bool = False,
) -> None:
    """Create or update a direct ref; recover once from a stale loose-object dirent."""
    try:
        repo.references.create(ref, oid, force=force)
        return
    except pygit2.GitError as exc:
        original = exc
    _refresh_loose_object_dirent(repo, oid, context=f"reference {ref!r}")
    try:
        repo.references.create(ref, oid, force=force)
    except pygit2.GitError as inner:
        msg = f"Git object {oid} not visible while creating reference {ref!r}: {inner}"
        raise pygit2.GitError(msg) from original


def set_reference_target(
    repo: pygit2.Repository,
    ref: str,
    oid: pygit2.Oid,
) -> None:
    """Set a direct ref target; recover once from a stale loose-object dirent."""
    try:
        repo.references[ref].set_target(oid)
        return
    except pygit2.GitError as exc:
        original = exc
    _refresh_loose_object_dirent(repo, oid, context=f"reference {ref!r}")
    try:
        repo.references[ref].set_target(oid)
    except pygit2.GitError as inner:
        msg = f"Git object {oid} not visible while updating reference {ref!r}: {inner}"
        raise pygit2.GitError(msg) from original


def create_commit_with_recovery(
    repo: pygit2.Repository,
    update_ref: str | None,
    author: pygit2.Signature,
    committer: pygit2.Signature,
    message: str,
    tree_oid: pygit2.Oid,
    parents: list[pygit2.Oid],
    encoding: str | None = None,
) -> pygit2.Oid:
    """Create a commit; recover once from a stale dirent on the just-written tree.

    Mirrors ``Repository.create_commit``. The recovery path forces a readdir
    on the tree OID's parent objects directory, which is the failure mode
    observed in MG-SHAKEOUT-001 (``KeyError: object not found - no match for
    id <tree>`` raised from ``create_commit`` after a fresh ``tb.write()``).
    """

    def _call() -> pygit2.Oid:
        if encoding is None:
            return repo.create_commit(update_ref, author, committer, message, tree_oid, parents)
        return repo.create_commit(update_ref, author, committer, message, tree_oid, parents, encoding)

    try:
        return _call()
    except (pygit2.GitError, KeyError) as exc:
        original: BaseException = exc
    _refresh_loose_object_dirent(repo, tree_oid, context="commit tree")
    try:
        return _call()
    except (pygit2.GitError, KeyError) as inner:
        msg = f"Tree object {tree_oid} not visible while creating commit: {inner}"
        raise pygit2.GitError(msg) from original


def _unpack_change(change: WorkspaceChange) -> tuple[str, bytes | None, int]:
    """Unpack a workspace change tuple, defaulting mode to 100644."""
    path = change[0]
    content = change[1]
    mode = normalize_git_filemode(change[2]) if len(change) > 2 else pygit2.GIT_FILEMODE_BLOB
    return path, content, mode


def validate_file_transitions(parent_tree: pygit2.Tree | None, changes: Sequence[WorkspaceChange]) -> None:
    """Reject type replacements before recording any prefix of a child diff.

    Copy carriers report both sides of a replacement. A native overlay can
    report only the new side, so also check its ancestors in the input tree.
    """
    targets = {change[0]: change[1] is not None for change in changes}
    for path, present in targets.items():
        parts = path.split("/")
        for index in range(1, len(parts)):
            ancestor = "/".join(parts[:index])
            if ancestor in targets:
                kind = "directory-to-file" if targets[ancestor] else "file-to-directory"
                raise UnsupportedOverlayEntryError(path=ancestor, kind=kind)
            if parent_tree is not None and tree_entry_filemode(parent_tree, ancestor) not in (
                None,
                pygit2.GIT_FILEMODE_TREE,
            ):
                raise UnsupportedOverlayEntryError(path=ancestor, kind="file-to-directory")
        if present and parent_tree is not None and tree_entry_filemode(parent_tree, path) == pygit2.GIT_FILEMODE_TREE:
            raise UnsupportedOverlayEntryError(path=path, kind="directory-to-file")


def build_tree(
    repo: pygit2.Repository,
    parent_tree_oid: pygit2.Oid | None,
    changes: tuple[WorkspaceChange, ...] | list[WorkspaceChange],
) -> pygit2.Oid:
    """Apply file changes to a parent workspace tree, return new tree OID.

    Each change is (path, content) or (path, content, git_filemode)
    where content=None means delete. When mode is absent, defaults to
    100644. Paths may be nested (e.g., "src/auth.py"). Handles arbitrary
    nesting via recursive subtree construction.

    Complexity: O(changed files), not O(total files).
    """
    parent_tree = require_tree(repo, parent_tree_oid, context="build_tree parent tree") if parent_tree_oid else None
    validate_file_transitions(parent_tree, changes)
    return _write_tree(repo, parent_tree, changes)


def _write_tree(
    repo: pygit2.Repository, parent_tree: pygit2.Tree | None, changes: Sequence[WorkspaceChange]
) -> pygit2.Oid:
    nested: dict[str, list[WorkspaceChange]] = defaultdict(list)
    flat: list[tuple[str, bytes | None, int]] = []

    for change in changes:
        path, content, mode = _unpack_change(change)
        if "/" in path:
            parts = path.split("/", 1)
            rest: WorkspaceChange = (
                (parts[1], content) if mode == pygit2.GIT_FILEMODE_BLOB else (parts[1], content, mode)
            )
            nested[parts[0]].append(rest)
        else:
            flat.append((path, content, mode))

    tb = repo.TreeBuilder(parent_tree) if parent_tree is not None else repo.TreeBuilder()

    for path, content, mode in flat:
        if content is None:
            try:
                tb.remove(path)
            except KeyError:
                pass
            except pygit2.GitError as exc:
                if "file isn't in the tree" not in str(exc):
                    raise
        else:
            blob_oid = repo.create_blob(content)
            insert_tree_entry(repo, tb, path, blob_oid, mode)

    for dirname, sub_changes in nested.items():
        existing_oid = None
        if parent_tree:
            existing_oid = tree_entry_id(parent_tree, dirname)
        existing = require_tree(repo, existing_oid, context="build_tree parent tree") if existing_oid else None
        sub_tree_oid = _write_tree(repo, existing, sub_changes)
        insert_tree_entry(repo, tb, dirname, sub_tree_oid, pygit2.GIT_FILEMODE_TREE)

    # Downstream consumers (insert_tree_entry on this OID, create_commit_with_recovery)
    # carry their own dirent-cache recovery; no preemptive readback is needed here.
    return tb.write()


def build_effect_meta_tree(
    repo: pygit2.Repository,
    effect_meta: dict[str, Any],
) -> pygit2.Oid:
    """Create the meta/ subtree with effect.json."""
    meta_tb = repo.TreeBuilder()
    meta_blob = repo.create_blob(json.dumps(effect_meta).encode())
    insert_tree_entry(repo, meta_tb, "effect.json", meta_blob, pygit2.GIT_FILEMODE_BLOB)
    return meta_tb.write()


def build_dual_tree(
    repo: pygit2.Repository,
    workspace_tree_oid: pygit2.Oid,
    meta_tree_oid: pygit2.Oid,
) -> pygit2.Oid:
    """Create root tree with workspace/ + meta/ subtrees."""
    root_tb = repo.TreeBuilder()
    insert_tree_entry(repo, root_tb, "workspace", workspace_tree_oid, pygit2.GIT_FILEMODE_TREE)
    insert_tree_entry(repo, root_tb, "meta", meta_tree_oid, pygit2.GIT_FILEMODE_TREE)
    return root_tb.write()


def create_signature(scope_name: str = "init") -> pygit2.Signature:
    """Create a standardized commit signature."""
    return pygit2.Signature("vcscore", f"vcscore@{scope_name}", int(time.time()), 0)


def causal_interval(
    repo: pygit2.Repository,
    ancestor: pygit2.Commit,
    descendant: pygit2.Commit,
) -> tuple[pygit2.Commit, ...]:
    """All commits in target ^baseline, with each parent before its children."""
    from vcs_core._errors import InvalidRepositoryStateError

    if ancestor.id == descendant.id:
        return ()
    if not repo.descendant_of(descendant.id, ancestor.id):
        raise InvalidRepositoryStateError("Materialized baseline is not reachable from the selected target.")
    walk = repo.walk(descendant.id, cast("Any", pygit2.GIT_SORT_TOPOLOGICAL | pygit2.GIT_SORT_REVERSE))
    walk.hide(ancestor.id)
    return tuple(walk)


def count_between(
    repo: pygit2.Repository,
    ancestor: pygit2.Commit,
    descendant: pygit2.Commit,
) -> int:
    """Count the same complete interval consumed by planning and verification."""
    return len(causal_interval(repo, ancestor, descendant))


def diff_workspace_trees(
    repo: pygit2.Repository,
    old_tree_oid: pygit2.Oid,
    new_tree_oid: pygit2.Oid,
) -> list[FileChange]:
    """Diff two workspace subtrees, returning FileChange DTOs."""
    diff = repo.diff(old_tree_oid, new_tree_oid)

    status_map = {
        pygit2.GIT_DELTA_ADDED: "added",
        pygit2.GIT_DELTA_MODIFIED: "modified",
        pygit2.GIT_DELTA_DELETED: "deleted",
    }

    files: list[FileChange] = []
    for patch in diff:
        if patch is None:
            continue
        delta = patch.delta
        path = delta.new_file.path if delta.status != pygit2.GIT_DELTA_DELETED else delta.old_file.path
        files.append(FileChange(path=path, status=status_map.get(delta.status, "unknown")))
    return files


def walk_workspace_tree(
    repo: pygit2.Repository,
    tree_oid: pygit2.Oid,
    prefix: str = "",
) -> list[tuple[str, pygit2.Oid, int]]:
    """Recursively list all blobs in a tree as (path, blob_oid, filemode) triples."""
    result: list[tuple[str, pygit2.Oid, int]] = []
    tree = require_tree(repo, tree_oid, context="workspace tree walk")
    for entry in tree:
        obj = require_object(repo, entry.id)
        if isinstance(obj, pygit2.Blob):
            result.append((prefix + str(entry.name), entry.id, entry.filemode))
        elif isinstance(obj, pygit2.Tree):
            result.extend(walk_workspace_tree(repo, entry.id, prefix + str(entry.name) + "/"))
    return result


def read_effect_json(
    repo: pygit2.Repository,
    commit: pygit2.Commit,
) -> dict[str, Any]:
    """Extract meta/effect.json from a commit. Returns {} on missing/invalid."""
    try:
        meta_blob = lookup_path(repo, commit.tree, "meta/effect.json")
        if not isinstance(meta_blob, pygit2.Blob):
            return {}
        return cast("dict[str, Any]", json.loads(meta_blob.data.decode()))
    except (KeyError, json.JSONDecodeError):
        return {}


_REPO_MUTATION_LOCKS_GUARD = threading.Lock()
_REPO_MUTATION_LOCKS: dict[str, threading.RLock] = {}


def repo_mutation_lock(repo_path: str) -> threading.RLock:
    """Serialize in-process mutation across all handles of the same repository."""
    canonical_path = os.path.realpath(os.path.abspath(repo_path))
    with _REPO_MUTATION_LOCKS_GUARD:
        lock = _REPO_MUTATION_LOCKS.get(canonical_path)
        if lock is None:
            lock = threading.RLock()
            _REPO_MUTATION_LOCKS[canonical_path] = lock
        return lock


def ensure_alternates(repo: pygit2.Repository, repo_path: Path, source_repo_path: Path) -> pygit2.Repository:
    """Configure ``objects/info/alternates`` so ``repo`` can read source ODB.

    libgit2 caches the alternates list at first object access, so this function
    writes the alternates entry idempotently and returns a freshly-opened
    repository handle that will discover the new alternate on its next ODB
    lookup. The original ``repo`` handle remains valid for the caller's
    bookkeeping but should not be used for object reads that depend on the
    alternate.
    """
    source_objects = (source_repo_path / "objects").resolve()
    if not source_objects.is_dir():
        raise InvalidRepositoryStateError(
            f"shared object repo does not contain an objects directory: {source_repo_path}"
        )
    alternates_path = Path(repo.path) / "objects" / "info" / "alternates"
    alternates_path.parent.mkdir(parents=True, exist_ok=True)
    desired_line = str(source_objects)
    existing_lines: list[str] = []
    if alternates_path.exists():
        existing_lines = [
            line.strip() for line in alternates_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        if desired_line in existing_lines:
            return repo
    new_lines = [*existing_lines, desired_line]
    alternates_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    # Re-open so libgit2 discovers the new alternate entry on its next lookup.
    return pygit2.Repository(str(repo_path))


def open_existing_bare(repo_path: str) -> pygit2.Repository:
    """Require an existing bare repository without initializing it."""
    if not os.path.exists(repo_path):  # noqa: PTH110
        raise FileNotFoundError(f"{repo_path} is not a vcs-core repository. Run `vcs-core init` first.")
    try:
        repo = pygit2.Repository(repo_path)
    except (pygit2.GitError, KeyError, ValueError) as exc:
        raise InvalidRepositoryStateError(
            f"{repo_path} is not an initialized vcs-core repository. Run `vcs-core init` first."
        ) from exc
    if not repo.is_bare:
        raise InvalidRepositoryStateError(f"{repo_path} is not a bare vcs-core repository. Run `vcs-core init` first.")
    return repo
