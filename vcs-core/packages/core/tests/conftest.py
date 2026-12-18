"""Shared test fixtures for vcs-core."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from vcs_core.testing import HOST_CACHE_HOME_ENV

if TYPE_CHECKING:
    from vcs_core.vcscore import VcsCore

from .support.builders import make_marker_filesystem_vcscore, make_store
from .support.capabilities import LocalBindCapability, probe_local_bind_capability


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


@pytest.fixture(autouse=True)
def _isolate_shared_runtime_cache(shared_runtime_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(shared_runtime_cache))


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    """Provide a temporary directory for a bare Git repository."""
    repo_path = tmp_path / ".vcscore"
    repo_path.mkdir()
    return repo_path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """Provide a temporary workspace directory."""
    return tmp_path


@pytest.fixture
def store(tmp_repo: Path):  # type: ignore[type-arg]
    """Provide an initialized Store with root commit."""
    s = make_store(tmp_repo.parent)
    s.create_root_commit()
    return s


@pytest.fixture
def mg(workspace: Path) -> VcsCore:
    """Provide an activated VcsCore with marker + filesystem substrates."""
    vcscore = make_marker_filesystem_vcscore(workspace, activate=True)
    try:
        yield vcscore
    finally:
        vcscore.deactivate()


@pytest.fixture(scope="session")
def local_bind_capability(tmp_path_factory: pytest.TempPathFactory) -> LocalBindCapability:
    """Report whether the current environment permits local listener bind()."""
    probe_dir = tmp_path_factory.mktemp("local-bind-capability")
    return probe_local_bind_capability(probe_dir)


@pytest.fixture
def requires_local_bind(local_bind_capability: LocalBindCapability) -> LocalBindCapability:
    """Skip tests that require real local listener sockets when unavailable."""
    if not local_bind_capability.available:
        pytest.skip(local_bind_capability.reason or "local listener bind is unavailable")
    return local_bind_capability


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
