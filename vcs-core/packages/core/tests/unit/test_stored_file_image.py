# under-test: vcs_core._stored_file_image
"""Exact-tree image traversal, malformed retained bytes and fresh-reader boundaries."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from vcs_core._stored_file_image import materialize_image, read_image_entries, verify_image_entries
from vcs_core.file_images import capture_file_image, combine_file_images
from vcs_core.runtime_api import PreparationImageRequest, PreparationPolicy, VcsCore
from vcs_core.testing import store_file_image_fixture


@pytest.fixture
def stored(tmp_path):
    roots = (tmp_path / "runtime-source", tmp_path / "task-source")
    for root, directory in zip(roots, ("runtime", "task"), strict=True):
        (root / directory / "empty").mkdir(parents=True)
        (root / directory / "file").write_bytes(b"captured-\x00\xff")
        (root / directory / "file-copy").write_bytes(b"captured-\x00\xff")
    images = tuple(capture_file_image(root) for root in roots)
    workspace = tmp_path / "workspace"
    refs = store_file_image_fixture(workspace, images)
    policy = PreparationPolicy(
        tmp_path / "controls", (combine_file_images(*(im.manifest for im in images)).ref.digest,)
    )
    core = VcsCore(str(workspace), substrates=[], preparation_policy=policy)
    return core, policy, PreparationImageRequest("image-one", *refs), images


def changed_image(core, image, sha, change):
    """Bypass producer validation to exercise actual malformed retained Git bytes."""
    repo = core._world_storage().store(image.store_id).repo
    commit = repo[pygit2.Oid(hex=image.head)]
    top = repo.TreeBuilder(commit.tree)
    data = repo.TreeBuilder(repo[commit.tree["data"].id])
    blobs = repo.TreeBuilder(repo[commit.tree["data/blobs"].id])
    if change == "missing":
        blobs.remove(sha)
    elif change not in {"parent_blob", "missing_parent"}:
        mode = {
            "executable": pygit2.GIT_FILEMODE_BLOB_EXECUTABLE,
            "symlink": pygit2.GIT_FILEMODE_LINK,
            "tree": pygit2.GIT_FILEMODE_TREE,
        }.get(change, pygit2.GIT_FILEMODE_BLOB)
        original = repo[commit.tree["data/blobs/" + sha].id].data
        raw = {"short": b"", "long": original + b"x", "digest": b"x" * len(original)}.get(change, original)
        oid = repo.TreeBuilder().write() if change == "tree" else repo.create_blob(raw)
        blobs.insert(sha, oid, mode)
    if change == "missing_parent":
        data.remove("blobs")
    else:
        data.insert(
            "blobs",
            repo.create_blob(b"not a directory") if change == "parent_blob" else blobs.write(),
            pygit2.GIT_FILEMODE_BLOB if change == "parent_blob" else pygit2.GIT_FILEMODE_TREE,
        )
    top.insert("data", data.write(), pygit2.GIT_FILEMODE_TREE)
    signature = pygit2.Signature("Test", "test@example.invalid")
    head = repo.create_commit(None, signature, signature, "changed bytes", top.write(), [])
    return replace(image, head=str(head))


@pytest.mark.parametrize(
    "change", ["missing", "short", "long", "digest", "executable", "symlink", "tree", "parent_blob", "missing_parent"]
)
def test_image_traversal_checks_each_new_coordinate_after_success(stored, change):
    core, _policy, request, captures = stored
    manager, image, manifest = core._world_storage(), request.runtime_image, captures[0].manifest
    expected = list(read_image_entries(manager, image, manifest))
    sha = next(entry["sha256"] for entry in manifest.entries() if entry["kind"] == "file")
    changed = changed_image(core, image, sha, change)
    with pytest.raises(ValueError):
        list(read_image_entries(manager, changed, manifest))
    assert list(read_image_entries(manager, image, manifest)) == expected


def test_image_traversals_keep_manifest_and_repository_correlations(stored, tmp_path):
    core, _policy, request, captures = stored
    other_refs = store_file_image_fixture(tmp_path / "other", captures)
    other = VcsCore(str(tmp_path / "other"), substrates=[])
    first = read_image_entries(core._world_storage(), request.runtime_image, captures[0].manifest)
    second = read_image_entries(other._world_storage(), other_refs[1], captures[1].manifest)
    first_rows, second_rows = [], []
    for left, right in zip(first, second, strict=True):
        first_rows.append(left)
        second_rows.append(right)
    assert [row[0] for row in first_rows] == captures[0].manifest.entries()
    assert [row[0] for row in second_rows] == captures[1].manifest.entries()
    assert first_rows[-1][1] == second_rows[-1][1] == b"captured-\x00\xff"
    with pytest.raises(ValueError, match="manifest"):
        list(read_image_entries(core._world_storage(), request.runtime_image, captures[1].manifest))
    with pytest.raises(ValueError, match="resource"):
        list(
            read_image_entries(
                core._world_storage(), replace(request.runtime_image, resource_id="other"), captures[0].manifest
            )
        )


def test_image_read_rechecks_corrupt_loose_blob_in_same_and_fresh_host(stored, tmp_path):
    core, _policy, request, captures = stored
    image, manifest = request.runtime_image, captures[0].manifest
    manager = core._world_storage()
    assert list(read_image_entries(manager, image, manifest))
    in_progress = read_image_entries(manager, image, manifest)
    assert next(raw for _entry, raw in in_progress if raw is not None) == b"captured-\x00\xff"
    store = manager.store(image.store_id)
    repo = store.repo
    sha = next(entry["sha256"] for entry in manifest.entries() if entry["kind"] == "file")
    oid = str(repo[pygit2.Oid(hex=image.head)].tree["data/blobs/" + sha].id)
    loose = Path(store.repo_path) / "objects" / oid[:2] / oid[2:]
    loose.chmod(0o600)
    loose.write_bytes(b"corrupt loose object")
    # The next alias of the same content must read bytes again, even within the
    # still-active traversal; retaining a tree must not become a blob/verdict cache.
    with pytest.raises((pygit2.GitError, KeyError)):
        list(in_progress)
    with pytest.raises((pygit2.GitError, KeyError)):
        list(read_image_entries(manager, image, manifest))
    record = tmp_path / "read-image.json"
    record.write_text(
        json.dumps(
            {
                "workspace": str(tmp_path / "workspace"),
                "image": image.to_json(),
                "manifest": manifest.canonical_bytes.decode(),
            }
        )
    )
    script = """import json,sys,pygit2
from vcs_core.runtime_api import VcsCore
from vcs_core._image_request import StoredFileImage
from vcs_core._file_image import FileImageManifest
from vcs_core._stored_file_image import read_image_entries
v=json.load(open(sys.argv[1])); core=VcsCore(v['workspace'],substrates=[])
try: list(read_image_entries(core._world_storage(),StoredFileImage.from_json(v['image']),FileImageManifest(v['manifest'].encode())))
except (pygit2.GitError,KeyError): print('refused')
else: raise AssertionError('corruption accepted')
"""
    assert subprocess.check_output([sys.executable, "-c", script, str(record)], timeout=20).strip() == b"refused"


def _count_traversals(monkeypatch):
    traversals = []

    def counting(*args, **kwargs):
        traversals.append(args[1].head)
        yield from read_image_entries(*args, **kwargs)

    monkeypatch.setattr("vcs_core._stored_file_image.read_image_entries", counting)
    return traversals


def _corrupt_first_blob(manager, image, manifest):
    store = manager.store(image.store_id)
    sha = next(entry["sha256"] for entry in manifest.entries() if entry["kind"] == "file")
    oid = str(store.repo[pygit2.Oid(hex=image.head)].tree["data/blobs/" + sha].id)
    loose = Path(store.repo_path) / "objects" / oid[:2] / oid[2:]
    loose.chmod(0o600)
    loose.write_bytes(b"corrupt loose object")


def test_verify_only_verdict_is_store_local_and_byte_reads_still_recheck(stored, tmp_path, monkeypatch):
    core, _policy, request, captures = stored
    image, manifest = request.runtime_image, captures[0].manifest
    manager = core._world_storage()
    traversals = _count_traversals(monkeypatch)
    verify_image_entries(manager, image, manifest)
    verify_image_entries(manager, image, manifest)
    assert len(traversals) == 1
    # Another exact manifest is its own verdict.
    verify_image_entries(manager, request.task_image, captures[1].manifest)
    assert len(traversals) == 2

    _corrupt_first_blob(manager, image, manifest)
    # A verify-only call may reuse the verdict, but no bytes are consumed through it.
    verify_image_entries(manager, image, manifest)
    assert len(traversals) == 2
    with pytest.raises((pygit2.GitError, KeyError)):
        list(read_image_entries(manager, image, manifest))
    root = tmp_path / "materialized"
    root.mkdir()
    with pytest.raises((pygit2.GitError, KeyError)):
        materialize_image(manager, image, manifest, root)
    # A reopened store starts without verdicts and refuses the damaged bytes.
    fresh = VcsCore(str(tmp_path / "workspace"), substrates=[])
    with pytest.raises((pygit2.GitError, KeyError)):
        verify_image_entries(fresh._world_storage(), image, manifest)


def test_refused_verification_is_never_recorded(stored, monkeypatch):
    core, _policy, request, captures = stored
    image, manifest = request.runtime_image, captures[0].manifest
    manager = core._world_storage()
    _corrupt_first_blob(manager, image, manifest)
    traversals = _count_traversals(monkeypatch)
    for _attempt in range(2):
        with pytest.raises((pygit2.GitError, KeyError)):
            verify_image_entries(manager, image, manifest)
    assert len(traversals) == 2


def test_verify_only_read_refuses_a_manifest_for_another_reference(stored):
    core, _policy, request, captures = stored
    with pytest.raises(ValueError, match="reference"):
        verify_image_entries(core._world_storage(), request.runtime_image, captures[1].manifest)


def test_materialization_rechecks_bytes_after_a_verdict_even_when_git_returns_a_blob(stored, tmp_path, monkeypatch):
    """A materialization after a recorded verdict must compare size and SHA-256 itself.

    Every other corruption test overwrites a loose object, which libgit2 refuses on its own.
    Here Git hands back a well-formed blob with the wrong bytes, so only the reader's compare
    can catch it.
    """
    import vcs_core._stored_file_image as implementation

    core, _policy, request, captures = stored
    image, manifest = request.runtime_image, captures[0].manifest
    manager = core._world_storage()
    verify_image_entries(manager, image, manifest)
    original = implementation._tree_blob

    def swapped(repo, tree, path, maximum):
        # Image entries are read from the ``data/blobs`` tree by bare SHA-256 name.
        raw = original(repo, tree, path, maximum)
        return b"x" * len(raw) if len(path) == 64 and set(path) <= set("0123456789abcdef") else raw

    monkeypatch.setattr(implementation, "_tree_blob", swapped)
    root = tmp_path / "materialized"
    root.mkdir()
    with pytest.raises(ValueError, match="missing or corrupt"):
        materialize_image(manager, image, manifest, root)
    with pytest.raises(ValueError, match="missing or corrupt"):
        list(read_image_entries(manager, image, manifest))
