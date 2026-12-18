"""Shared fixtures for the top-level integration suite."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING

import pytest
from vcs_core.testing import HOST_CACHE_HOME_ENV

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolate_process_environment():
    """Snapshot and restore ``os.environ`` around every test — belt-and-braces.

    Protects against any test that writes process env directly leaking state
    into later in-process ``CliRunner`` calls. A d2 guard
    (test_meta_cli_mutates_no_ambient_process_env) keeps the CLI itself honest.
    """
    saved = dict(os.environ)
    try:
        yield
    finally:
        for key in set(os.environ) - set(saved):
            del os.environ[key]
        for key, value in saved.items():
            if os.environ.get(key) != value:
                os.environ[key] = value


@pytest.fixture(scope="session")
def shared_runtime_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One shared-runtime cache per test session, shared by its xdist workers.

    Synthetic test runtimes must not enter, or evict from, the per-user cache.
    """
    base = tmp_path_factory.getbasetemp()
    root = (base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base) / "shared-runtime-cache"
    with contextlib.suppress(FileExistsError):
        root.mkdir(mode=0o700)
    return root.resolve(strict=True)


@pytest.fixture(scope="session")
def interpreter_layers() -> str:
    """The real per-user interpreter-layer directory, resolved before any cache-home redirection."""
    from shepherd_dialect.workspace_control.runtime_release import default_layer_root

    return str(default_layer_root())


@pytest.fixture(autouse=True)
def _isolate_shared_runtime_cache(
    shared_runtime_cache: Path, interpreter_layers: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shepherd_dialect.workspace_control.runtime_release import LAYERS_ENV

    # The installed interpreter layer stays shared; only rebuildable runtime generations move.
    monkeypatch.setenv(LAYERS_ENV, interpreter_layers)
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(shared_runtime_cache))


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Let pytest remove read-only shared-runtime trees once every worker has finished."""
    if hasattr(session.config, "workerinput"):
        return  # an xdist worker: other workers may still hold these trees
    from vcs_core.testing import restore_owner_write

    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is not None:
        restore_owner_write(factory.getbasetemp())


@pytest.fixture(autouse=True)
def _isolate_workspace_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Share one private installation namespace only with this test's children."""
    home = tmp_path_factory.mktemp("installation") / "home"
    monkeypatch.setenv("VCS_CORE_HOME", str(home))
