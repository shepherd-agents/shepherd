# under-test: vcs_core._app
"""Recovery diagnostics must come from one inert view of the original run."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from vcs_core._app import AppCommandBlocked, VcsCoreApp
from vcs_core.cli import main
from vcs_core.runtime_api import initialize_project

from .test_restore_physical import _core, _git, _select, _signature, _stop_after

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core.types import MaterializationPlan


def _inspect(project: Path) -> MaterializationPlan:
    with VcsCoreApp.inspect_existing(str(project)) as app:
        summary = app.repo_status()
        with pytest.raises(AppCommandBlocked) as blocked:
            app.push(dry_run=True)
    assert summary.pending_plan is not None
    assert summary.pending_plan == blocked.value.pending_plan
    assert summary.blockers == blocked.value.blockers
    assert all("force" not in (blocker.hint or "") for blocker in summary.blockers)
    return summary.pending_plan


def test_status_and_preview_identify_progress_without_authorizing_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "--template=")
    (project / ".gitignore").write_text("*.log\n")
    (project / "b").write_text("original")
    _git(project, "add", "--", ".")
    _git(project, "commit", "-qm", "initial")
    scratch = project / "later.log"
    scratch.write_text("outside")
    setup = initialize_project(project, adoption="worktree")
    owner = _select(project, {".gitignore": b"*.other\n", "b": b"changed"})
    _stop_after(owner, ".gitignore", monkeypatch)
    before = _signature(project, setup.repository.parent)
    plan = _inspect(project)
    assert plan.recovery["verdict"] == "blocked"
    assert "later.log" in plan.recovery["diagnostic"]
    assert ".gitignore" in plan.recovery["diagnostic"]
    assert "previously ignored" in plan.recovery["diagnostic"]
    assert "repair" not in plan.recovery["next_action"]
    assert plan.physical_writes == 1
    assert {entry.path: entry.action for entry in plan.checkout} == {".gitignore": "completed", "b": "replace"}
    with monkeypatch.context() as env:
        env.chdir(project)
        for command in [["status"], ["push", "--dry-run"]]:
            report = CliRunner().invoke(main, command)
            assert report.exit_code == (0 if command[0] == "status" else 1), report.output
            assert "later.log" in report.output
            assert "previously ignored" in report.output
            assert "completed" in report.output
            assert "replace" in report.output
            assert "--mode repair" not in report.output
        report = CliRunner().invoke(main, ["push", "--dry-run", "--json"])
        assert report.exit_code == 1
        details = json.loads(report.output)
        assert details["blocked"]
        assert details["physical_writes"] == 1
        assert details["recovery"] == plan.recovery
        assert details["files"] == [asdict(entry) for entry in plan.checkout]
    assert before == _signature(project, setup.repository.parent)
    scratch.rename(tmp_path / "parked")
    before = _signature(project, setup.repository.parent)
    plan = _inspect(project)
    assert plan.recovery["verdict"] == "outstanding"
    assert "--mode repair" in plan.recovery["next_action"]
    assert before == _signature(project, setup.repository.parent)
    _core(project).recover_materialization(mode="repair")
    assert (project / "b").read_text() == "changed"
    assert (tmp_path / "parked").read_text() == "outside"
