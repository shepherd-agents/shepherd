"""Managed dispatch enforces the private-home read boundary on macOS."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from vcs_core.runtime_api import Store, VcsCore, build_builtin_substrate_context, initialize_project
from vcs_core.substrates import DeclarativeFilesystemSubstrate, MarkerSubstrate

from shepherd_dialect import ShepherdRunDriver
from shepherd_dialect.provider_runtime import ExecutionProviderResult

if TYPE_CHECKING:
    from vcs_core.spi import ConfinementSpec, ExecutionCapability

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")


def _task(stack, **kwargs) -> None:
    del stack, kwargs


class _LocalCheck:
    provider_id = "local-check"

    def __init__(self, other: Path) -> None:
        self.other = other

    def execute(
        self, task_body, stack, context, args, *, execution: ExecutionCapability, confinement: ConfinementSpec
    ) -> ExecutionProviderResult:
        command = """
from pathlib import Path
import os,sys,errno
assert 'VCS_CORE_HOME' not in os.environ
assert Path("selected").read_text() == "allowed"
try:
    Path(sys.argv[1]).read_bytes()
except OSError as exc:
    assert exc.errno == errno.EPERM
else:
    raise AssertionError("private workspace history readable")
"""
        result = execution.launch_confined(
            [sys.executable, "-I", "-B", "-S", "-c", command, str(self.other)], confinement
        )
        assert result.returncode == 0, result.stderr
        return ExecutionProviderResult(outcome={"status": "ok", "value": "blocked"})


@pytest.mark.parametrize("may", ["Permissive", "ReadOnly"])
@pytest.mark.parametrize("backend", ["copy", "clonefile"])
def test_jailed_dispatch_guards_other_installations(tmp_path: Path, may: str, backend: str) -> None:
    first, second = (tmp_path / name for name in ("first", "second"))
    for project in (first, second):
        project.mkdir()
        (project / "selected").write_text("allowed")
    item, neighbor = (
        initialize_project(path, adoption="worktree", require_git=True, init_git=True) for path in (first, second)
    )
    home = Path(os.environ["VCS_CORE_HOME"]).resolve()
    other = neighbor.repository / "identity.json"
    assert other.is_relative_to(home)
    original = other.read_bytes()
    store = Store.open_existing(str(item.repository))
    ctx = build_builtin_substrate_context(store, workspace=first, config={"backend": backend})
    mg = VcsCore(
        str(first),
        substrates=[MarkerSubstrate(ctx), DeclarativeFilesystemSubstrate(ctx), ShepherdRunDriver()],
        store=store,
    )
    mg.activate()
    try:
        assert not Path(mg.overlay_mount_path_for_scope(mg.ground)).is_relative_to(home)
        outcome = mg.execute_recorded(
            "runtime", "run", scope=mg.ground, task_id=f"{__name__}:_task", may=may, provider=_LocalCheck(other)
        )
        assert outcome.value.transitions[0].payload["portable_core"]["outcome"]["status"] == "ok"
    finally:
        mg.deactivate()
    assert other.read_bytes() == original
