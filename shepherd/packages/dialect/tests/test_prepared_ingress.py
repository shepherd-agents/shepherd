from __future__ import annotations

import sys

import pytest

from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.prepared_ingress import capture_import_path, capture_source_text


def test_source_text_capture_preserves_bytes_without_execution():
    source = "raise RuntimeError('capture must not execute')\ndef work() -> int: return 1\n"
    captured = capture_source_text(module="pkg.work", qualname="work", source_text=source)
    paths = {entry["path"] for entry in captured.image.manifest.entries()}
    assert "task/pkg/work.py" in paths
    assert any(blob.data == source.encode() for blob in captured.image.blobs)


def test_import_path_capture_uses_filesystem_without_importing_parent(tmp_path, monkeypatch):
    package = tmp_path / "danger"
    package.mkdir()
    (package / "__init__.py").write_text("raise RuntimeError('parent imported')\n")
    source = "raise RuntimeError('module imported')\ndef work() -> int: return 1\n"
    (package / "task.py").write_text(source)
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    captured = capture_import_path("danger.task:work")
    assert captured.module == "danger.task"
    assert "danger" not in sys.modules
    assert any(blob.data == source.encode() for blob in captured.image.blobs)


@pytest.mark.parametrize("value", ["work", "work:", ":work", "bad-name:work"])
def test_import_path_capture_refuses_noncanonical_or_missing_sources(value):
    with pytest.raises(TaskRegistrationError, match=r"canonical|identifier|exactly one"):
        capture_import_path(value)
