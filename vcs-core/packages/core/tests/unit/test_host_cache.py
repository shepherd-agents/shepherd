# under-test: vcs_core._host_cache
"""The host cache home is durable, overridable and owner-only."""

from __future__ import annotations

from pathlib import Path

import pytest
from vcs_core._host_cache import HOST_CACHE_HOME_ENV, host_cache_home, owned_cache_directory


def test_override_is_honoured_and_must_be_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(tmp_path / "override"))
    assert host_cache_home() == (tmp_path / "override").resolve()
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, "relative/cache")
    with pytest.raises(ValueError, match="absolute"):
        host_cache_home()


def test_default_is_the_cache_home_not_the_temporary_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_CACHE_HOME_ENV, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert host_cache_home() == (tmp_path / "xdg").resolve()
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert host_cache_home() == (tmp_path / "home" / ".cache").resolve()


def test_owned_directories_are_created_owner_only_and_foreign_modes_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(tmp_path))
    created = owned_cache_directory("vcs-core", "shared-runtime")
    assert created == (tmp_path / "vcs-core" / "shared-runtime").resolve()
    for path in (created, created.parent):
        assert path.stat().st_mode & 0o777 == 0o700
    created.chmod(0o755)
    with pytest.raises(PermissionError, match="unsafe ownership or mode"):
        owned_cache_directory("vcs-core", "shared-runtime")
