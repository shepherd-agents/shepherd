# under-test: vcs_core._raw_file_content
"""Independent filesystem/byte references for the captured-image boundary."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest
from vcs_core._raw_file_content import validate_raw_files
from vcs_core.file_images import FileImageManifest, capture_file_image, combine_file_images, file_image_content
from vcs_core.spi import RawFilePut
from vcs_core.testing import store_file_image_fixture

ROOT = {"path": ".", "kind": "directory", "mode": 0o755}


def file(path="file", raw=b"\x00\xffbinary", **changes):
    return {
        "path": path,
        "kind": "file",
        "mode": 0o444,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        **changes,
    }


@pytest.mark.parametrize(
    "entry",
    [
        file(mode=True),
        file(size=True),
        file(size=-1),
        file(size=256 * 1024 * 1024 + 1),
        file(sha256="A" * 64),
        file(kind="symlink"),
        file(path="../escape"),
        file(path="a/../escape"),
        file(path="a/./escape"),
        file(path="a/"),
        file(path="/escape"),
        file(path="a\\b"),
        file(path="parent/missing"),
        file(mode=0o644),
        file(extra=True),
    ],
)
def test_manifest_refuses_invalid_entries(entry):
    with pytest.raises(ValueError):
        FileImageManifest.from_entries([ROOT, entry])


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [file(path=".")],
        [ROOT, file("a"), file("a")],
        [ROOT, file("A"), file("a")],
        [ROOT, file("e\u0301"), file("é")],
        [ROOT, file("a"), file("a/b")],
        [ROOT, file("z"), file("a")],
        [ROOT, *(file(str(i), size=256 * 1024 * 1024) for i in range(5))],
    ],
)
def test_manifest_refuses_invalid_namespaces(entries):
    with pytest.raises(ValueError):
        FileImageManifest.from_entries(entries)


def test_manifest_bytes_and_entry_counts_are_bounded():
    entries = [ROOT, *({"path": f"d{i:05}", "kind": "directory", "mode": 0o755} for i in range(9999))]
    manifest = FileImageManifest.from_entries(entries)
    assert len(manifest.entries()) == 10000
    assert FileImageManifest(manifest.canonical_bytes).ref == manifest.ref
    assert manifest.ref.digest == "sha256:" + hashlib.sha256(manifest.canonical_bytes).hexdigest()
    with pytest.raises(ValueError):
        FileImageManifest(manifest.canonical_bytes.replace(b'"schema":', b'"schema":"forged","schema":'))
    with pytest.raises(ValueError):
        FileImageManifest(b" " * (8 * 1024 * 1024 + 1))
    with pytest.raises(ValueError):
        FileImageManifest.from_entries([ROOT, file(sha256=float("inf"))])


def test_capture_preserves_binary_bytes_empty_directories_and_normalized_modes(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    (root / "empty").mkdir()
    (root / "binary").write_bytes(b"\x00\xff\x80")
    (root / "executable").write_bytes(b"run")
    (root / "executable").chmod(0o755)
    captured = capture_file_image(root)
    assert captured.manifest.entries() == [
        ROOT,
        file("binary", b"\x00\xff\x80"),
        {"path": "empty", "kind": "directory", "mode": 0o755},
        file("executable", b"run", mode=0o555),
    ]
    (root / "binary").write_bytes(b"changed")
    assert {blob.data for blob in captured.blobs} == {b"\x00\xff\x80", b"run"}
    assert capture_file_image(root).manifest.ref != captured.manifest.ref
    (root / "link").symlink_to("binary")
    with pytest.raises(ValueError, match="links"):
        capture_file_image(root)
    with pytest.raises(OSError):
        capture_file_image(root / "link")


def test_component_composition_and_raw_tree_collisions(tmp_path):
    first = FileImageManifest.from_entries([ROOT, file("runtime")])
    second = FileImageManifest.from_entries([ROOT, file("task")])
    assert [entry["path"] for entry in combine_file_images(first, second).entries()] == [".", "runtime", "task"]
    with pytest.raises(ValueError):
        combine_file_images(first, first)
    with pytest.raises(ValueError):
        RawFilePut("../outside", b"bytes")
    with pytest.raises(ValueError):
        RawFilePut("file", bytearray(b"mutable"))
    root = tmp_path / "source"
    root.mkdir()
    (root / "file").write_bytes(b"binary\x00\xff")
    image = capture_file_image(root)
    draft = file_image_content((image,))
    assert draft.raw_puts[0].data == b"binary\x00\xff"
    assert json.dumps(draft.manifest).find("binary") == -1
    # Store preparation and full sidecar/byte readback are exercised by this test fixture.
    (ref,) = store_file_image_fixture(tmp_path / "workspace", (image,))
    assert ref.ref == image.manifest.ref
    forged = replace(image, blobs=(RawFilePut(image.blobs[0].path, b"wrong"),))
    # The image checker, separate from generic raw storage, must reject this at leasing.
    assert file_image_content((forged,)).raw_puts[0].data == b"wrong"


@pytest.mark.parametrize(
    ("raw", "json_paths", "deletes"),
    [
        ((RawFilePut("a", b"1"), RawFilePut("a", b"2")), (), ()),
        ((RawFilePut("a", b"1"),), ("a",), ()),
        ((RawFilePut("a/b", b"1"),), ("a",), ()),
        ((RawFilePut("a", b"1"),), (), ("a",)),
    ],
)
def test_raw_and_json_namespaces_cannot_collide(raw, json_paths, deletes):
    with pytest.raises(ValueError):
        validate_raw_files(raw, json_paths, deletes)


def test_capture_refuses_oversized_file_before_reading_bytes(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    with (root / "too-large").open("wb") as stream:
        stream.truncate(256 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="byte budget"):
        capture_file_image(root)
