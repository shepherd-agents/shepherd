"""Trusted Linux source-link rules, exercised on real files without native execution."""

import pytest

from shepherd_dialect.workspace_control._linux_runtime import _trusted_file


def test_reviewed_file_links_materialize_without_directory_or_root_escape(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "lib").mkdir()
    target = root / "lib/real.so"
    target.write_bytes(b"reviewed")
    (root / "lib/alias.so").symlink_to("real.so")
    assert _trusted_file(root / "lib/alias.so", (root,)) == target
    assert _trusted_file(root / "lib/../lib/alias.so", (root,)) == target
    (root / "redirect").symlink_to(root / "lib", target_is_directory=True)
    with pytest.raises(ValueError, match="directory link"):
        _trusted_file(root / "redirect/real.so", (root,))
    with pytest.raises(ValueError, match="reviewed roots"):
        _trusted_file(root / "../outside", (root,))
    (root / "escape.so").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="reviewed roots"):
        _trusted_file(root / "escape.so", (root,))


@pytest.mark.parametrize("component", ["missing", "ordinary-file"])
def test_parent_steps_require_existing_directories(tmp_path, component):
    (tmp_path / "target").write_bytes(b"reviewed")
    (tmp_path / "ordinary-file").write_bytes(b"not a directory")
    source = tmp_path / component / ".." / "target"
    error = FileNotFoundError if component == "missing" else NotADirectoryError
    with pytest.raises(error):
        source.read_bytes()
    with pytest.raises(ValueError, match="directory"):
        _trusted_file(source, (tmp_path,))


@pytest.mark.parametrize("target", ["./real", "dir/../real", "real/", "dir//real", "cycle"])
def test_raw_link_spelling_and_cycles_refuse_before_normalization(tmp_path, target):
    (tmp_path / "dir").mkdir()
    (tmp_path / "real").write_bytes(b"file")
    (tmp_path / "cycle").symlink_to(target)
    with pytest.raises(ValueError, match=r"spelling|cycled"):
        _trusted_file(tmp_path / "cycle", (tmp_path,))
