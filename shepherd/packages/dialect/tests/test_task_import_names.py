"""Task top-level module names never repeat the standard library or the runtime's packages."""

from __future__ import annotations

import importlib.machinery
from typing import TYPE_CHECKING

import pytest
from vcs_core.file_images import FileImageManifest, capture_file_image

from shepherd_dialect.workspace_control.preparation_runtime import (
    IMPORT_PATHS,
    PACKAGES_ROOT,
    STDLIB_ROOTS,
    TASK_ROOT,
    importable_names,
    validate_task_import_names,
)

if TYPE_CHECKING:
    from pathlib import Path


def _image(root: Path, files: tuple[str, ...]) -> FileImageManifest:
    for relative in files:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    return capture_file_image(root).manifest


@pytest.fixture
def runtime(tmp_path: Path) -> FileImageManifest:
    return _image(
        tmp_path / "runtime",
        (
            "runtime/lib/python3.12/json/__init__.py",
            "runtime/lib/python3.12/only_in_this_runtime.py",
            "runtime/lib/python3.12/lib-dynload/_ssl.cpython-312-darwin.so",
            "packages/shepherd/__init__.py",
            "packages/pydantic_core/__init__.py",
            "packages/_cffi_backend.cpython-312-darwin.so",
            "packages/typing_extensions.py",
            "packages/pygit2.libs/libgit2.dylib",
            "packages/shepherd-1.0.dist-info/RECORD",
        ),
    )


def test_the_task_comes_first_and_the_standard_library_precedes_runtime_packages() -> None:
    assert (TASK_ROOT, *STDLIB_ROOTS, PACKAGES_ROOT) == IMPORT_PATHS
    assert IMPORT_PATHS.index(PACKAGES_ROOT) > max(IMPORT_PATHS.index(root) for root in STDLIB_ROOTS)


def test_importable_names_follow_the_import_system_from_paths_alone(runtime: FileImageManifest) -> None:
    assert importable_names(runtime, PACKAGES_ROOT) == {
        "shepherd",
        "pydantic_core",
        "_cffi_backend",
        "typing_extensions",
    }
    assert importable_names(runtime, STDLIB_ROOTS[0]) == {"json", "only_in_this_runtime"}
    assert importable_names(runtime, STDLIB_ROOTS[1]) == {"_ssl"}


@pytest.mark.parametrize(
    ("files", "match"),
    [
        (("task/json.py",), "standard-library"),
        (("task/email/message.py",), "standard-library"),  # a namespace directory
        (("task/time.py",), "standard-library"),  # built in: no file in the runtime
        (("task/only_in_this_runtime.py",), "standard-library"),  # on disk in this runtime only
        (("task/__main__.py",), "reserved"),
        (("task/shepherd.py",), "package of the prepared runtime"),
        (("task/pydantic_core/__init__.py",), "package of the prepared runtime"),
        (("task/work.py", "task/typing_extensions.py"), "package of the prepared runtime"),
        (("task/work.py", "task/shepherd.so"), "package of the prepared runtime"),  # untagged extension
        (("task/work.py", "task/shepherd.abi3.so"), "package of the prepared runtime"),
        (("task/work.py", "task/json.so"), "standard-library"),
        (("task/work.py", "task/shepherd.pyd"), "package of the prepared runtime"),
    ],
)
def test_task_names_that_repeat_the_runtime_refuse(
    tmp_path: Path, runtime: FileImageManifest, files: tuple[str, ...], match: str
) -> None:
    task = _image(tmp_path / "task", files)
    with pytest.raises(ValueError, match=match):
        validate_task_import_names(runtime, task)


def test_distinct_task_names_are_admitted(tmp_path: Path, runtime: FileImageManifest) -> None:
    task = _image(
        tmp_path / "task",
        ("task/work.py", "task/review/work.py", "task/notes.txt", "task/json-schema/data.json", "outside/json.py"),
    )
    validate_task_import_names(runtime, task)
    assert importable_names(task, TASK_ROOT) == {"work", "review"}


@pytest.mark.parametrize("suffix", importlib.machinery.all_suffixes())
def test_every_suffix_this_interpreter_imports_is_a_task_module_name(tmp_path: Path, suffix: str) -> None:
    """The path rule covers the running interpreter's source, bytecode and extension suffixes."""
    task = _image(tmp_path / "task", ("task/shepherd" + suffix,))
    assert importable_names(task, TASK_ROOT) == {"shepherd"}


def test_target_names_are_independent_of_client_stdlib(tmp_path, runtime, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "stdlib_module_names", frozenset({"client_only"}))
    for name in ("time", "audioop", "_xxsubinterpreters"):
        source = _image(tmp_path / name, (f"task/{name}.py",))
        with pytest.raises(ValueError, match="standard-library"):
            validate_task_import_names(runtime, source)
    validate_task_import_names(runtime, _image(tmp_path / "client", ("task/client_only.py",)))
