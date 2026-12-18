"""The reviewed task worker is a pinned interpreter and a closed, first-party module set."""

from __future__ import annotations

import fcntl
import hashlib
import io
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from shepherd_dialect.workspace_control import runtime_release
from shepherd_dialect.workspace_control._runtime_packages import GUEST_FILES, select_runtime_packages
from shepherd_dialect.workspace_control.runtime_release import RELEASES

if TYPE_CHECKING:
    from pathlib import Path


def test_exact_worker_module_inventory():
    """Compare the selected modules with the reviewed guest inventory."""
    expected = {
        "packages/shepherd/__init__.py",
        "packages/shepherd_runtime/__init__.py",
        "packages/shepherd_runtime/nucleus/__init__.py",
        "packages/shepherd_runtime/nucleus/handles.py",
        "packages/shepherd_dialect/__init__.py",
        "worker/declaration_worker.py",
        *{
            f"packages/shepherd_dialect/workspace_control/{name}.py"
            for name in (
                "__init__",
                "_declaration_types",
                "_grant_values",
                "_prepared_json",
                "_prepared_task_runner",
                "_worker_target",
                "prepared_contracts",
                "prepared_types",
                "task_values",
                "task_wire",
            )
        },
    }
    assert {entry.target for entry in select_runtime_packages()} == expected == GUEST_FILES.keys()
    assert all(path.startswith(("shepherd_dialect/", "shepherd_runtime/")) for path in GUEST_FILES.values())


def test_each_supported_platform_pins_one_release_of_the_same_interpreter() -> None:
    """Both platforms run the same upstream CPython release, pinned by archive name and digest."""
    assert {(release.os, release.arch) for release in RELEASES.values()} == {("darwin", "arm64"), ("linux", "aarch64")}
    assert {release.python_version for release in RELEASES.values()} == {"3.12.13"}
    for release in RELEASES.values():
        assert release.archive.startswith(f"cpython-{release.python_version}+{release.tag}-")
        assert release.archive.endswith("-install_only_stripped.tar.gz")
        assert len(release.sha256) == 64


def test_concurrent_offline_installers_publish_one_frozen_layer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both callers start cold. A waiter must see a complete, verified first publication."""
    archive = tmp_path / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        data = b"generated interpreter"
        info = tarfile.TarInfo("python/bin/python3.12")
        info.mode = 0o755
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    pin = replace(
        next(iter(RELEASES.values())), archive=archive.name, sha256=hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    root = tmp_path / "layers"
    monkeypatch.setenv(runtime_release.LAYERS_ENV, str(root))
    monkeypatch.setattr(runtime_release, "current_release", lambda: pin)

    # Wait for both callers at the real installation lock. During extraction
    # prove that the second descriptor cannot yet acquire it, then let it wait
    # normally while the first caller finishes.
    ready = threading.Barrier(2, timeout=15)
    staged = threading.Event()
    blocked = threading.Event()
    publish = threading.Event()
    builds = []
    extract = runtime_release._extract_selected

    def observe_lock(fd: int, operation: int) -> None:
        if operation == fcntl.LOCK_EX and ready.wait() == 1:
            assert staged.wait(15)
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, operation | fcntl.LOCK_NB)
            blocked.set()
        fcntl.flock(fd, operation)

    def pause(source: Path, destination: Path) -> int:
        count = extract(source, destination)
        builds.append(destination)
        staged.set()
        assert publish.wait(15)
        return count

    locks = SimpleNamespace(flock=observe_lock, LOCK_EX=fcntl.LOCK_EX, LOCK_UN=fcntl.LOCK_UN)
    monkeypatch.setattr(runtime_release, "fcntl", locks)
    monkeypatch.setattr(runtime_release, "_extract_selected", pause)
    assert not root.exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        installs = [pool.submit(runtime_release.install_interpreter_layer, archive) for _ in range(2)]
        try:
            assert blocked.wait(15)
            assert not any(future.done() for future in installs)
            with pytest.raises(RuntimeError, match="not installed"):
                runtime_release.verify_interpreter_layer()
        finally:
            publish.set()
        tree = root.resolve() / pin.sha256
        assert [future.result(timeout=15) for future in installs] == [tree, tree]
    assert len(builds) == 1
    assert runtime_release.verify_interpreter_layer() == tree
    assert (tree / "bin/python3.12").read_bytes() == data
    assert {p.name for p in root.iterdir()} == {pin.sha256 + suffix for suffix in ("", ".json", ".lock")}
    assert all(path.stat().st_mode & 0o222 == 0 for path in (tree, *tree.rglob("*")))
