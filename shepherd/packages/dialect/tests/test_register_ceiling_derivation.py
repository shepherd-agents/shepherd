"""Prepared registration derives task ceilings and publishes trusted provenance.

The confined declaration worker normalizes grants, while the host independently recomputes the
effective ceiling. Canonical import paths and explicit source share that route. Caller metadata
cannot impersonate coordinator-owned provenance, and supported source records never claim a retired
callable origin.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest
from test_register_ergonomics import _make_workspace

from shepherd_dialect.workspace_control.workspace import RunStartError, TaskRegistrationError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from shepherd_dialect.workspace_control import ShepherdWorkspace


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[ShepherdWorkspace]:
    ws = _make_workspace(tmp_path / "ws")
    try:
        yield ws
    finally:
        ws.close()


_GRANT_MODULE_SOURCE = '''
from __future__ import annotations

import shepherd as sp

def ro_only(docs: sp.May[sp.GitRepo, sp.ReadOnly], note: str) -> None:
    """All grants read-only."""

def bare_rw(repo: sp.GitRepo, note: str) -> None:
    """Bare GitRepo is the writable workspace-handle spelling."""

def rw_only(repo: sp.May[sp.GitRepo, sp.ReadWrite], note: str) -> None:
    """One read-write grant."""

def mixed(docs: sp.May[sp.GitRepo, sp.ReadOnly], backend: sp.May[sp.GitRepo, sp.ReadWrite]) -> None:
    """Read-only plus read-write joins to read-write."""

def no_grant(note: str, count: int) -> None:
    """No authority grants at all."""
'''


@pytest.fixture
def grant_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    module_dir = tmp_path / "gmod"
    module_dir.mkdir()
    (module_dir / "ceiling_grant_tasks.py").write_text(_GRANT_MODULE_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(module_dir))
    import importlib
    import sys

    sys.modules.pop("ceiling_grant_tasks", None)
    importlib.import_module("ceiling_grant_tasks")
    return "ceiling_grant_tasks"


def _provenance(version) -> str | None:
    return version.metadata.get("shepherd.ceiling_provenance")


@pytest.mark.prepared_native
def test_explicit_supported_override_wins_and_is_recorded(workspace, grant_module) -> None:
    version = workspace.tasks.register(
        "ceiling_grant_tasks:ro_only",
        may_default="ReadWrite",
        task_id="ceiling.ro_override",
    ).definition
    assert version.may_default == "ReadWrite"
    assert _provenance(version) == "explicit"


@pytest.mark.prepared_native
def test_import_path_and_explicit_source_share_ceiling_derivation(workspace, grant_module) -> None:
    via_import = workspace.tasks.register("ceiling_grant_tasks:ro_only", task_id="uniform.import").definition
    via_source = workspace.tasks.register_source(
        task_id="uniform.source",
        module="uniform_source_tasks",
        source_text=textwrap.dedent(
            """
            from shepherd import GitRepo, May, ReadOnly

            def ro_only(docs: May[GitRepo, ReadOnly], note: str) -> None:
                pass
            """
        ),
        entrypoint="ro_only",
    ).definition
    bare_import = workspace.tasks.register("ceiling_grant_tasks:bare_rw", task_id="bare.import").definition
    bare_source = workspace.tasks.register_source(
        task_id="bare.source",
        module="bare_source_tasks",
        source_text=textwrap.dedent(
            """
            from shepherd import GitRepo

            def bare_rw(repo: GitRepo, note: str) -> None:
                pass
            """
        ),
        entrypoint="bare_rw",
    ).definition
    assert {(version.may_default, _provenance(version)) for version in (via_import, via_source)} == {
        ("ReadOnly", "derived")
    }
    assert {(version.may_default, _provenance(version)) for version in (bare_import, bare_source)} == {
        ("ReadWrite", "derived")
    }
    for version in (via_import, via_source, bare_import, bare_source):
        assert "shepherd.derived_from_callable" not in version.metadata


@pytest.mark.prepared_native
def test_derived_readonly_ceiling_refuses_widening_before_body(workspace, grant_module) -> None:
    workspace.tasks.register("ceiling_grant_tasks:ro_only", task_id="ceiling.reader")
    with pytest.raises(RunStartError, match="exceeds task may_default='ReadOnly'"):
        workspace.run(
            "ceiling.reader",
            repo=workspace.git_repo(),
            args={"note": "x"},
            may="ReadWrite",
            placement="advisory",
        )


@pytest.mark.parametrize(
    "reserved_key",
    ["shepherd.ceiling_provenance", "shepherd.derived_from_callable"],
)
def test_reserved_metadata_key_collision_refuses_before_preparation(workspace, monkeypatch, reserved_key) -> None:
    def unexpected_owner(*_args, **_kwargs):
        pytest.fail("reserved metadata must refuse before prepared-owner acquisition")

    monkeypatch.setattr(workspace.tasks, "_prepared_owner", unexpected_owner)
    with pytest.raises(TaskRegistrationError, match="reserved"):
        workspace.tasks.register_source(
            task_id="collision",
            module="collision_task",
            source_text="def work(value: int) -> int:\n    return value\n",
            entrypoint="work",
            metadata={reserved_key: "caller value"},
        )
