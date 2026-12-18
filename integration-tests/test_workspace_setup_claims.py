"""Exercise real Git setup claims and interrupted publication from independent private homes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from vcs_core import Store
from vcs_core.testing import read_checkpoint, read_materialization_run
from workspace_index_observation import inventory, seed_repository

SHELL = "shepherd"
CORE = "vcs-core"
_EXIT = 78
_STOP = """
import os, sys
from vcs_core import _installation as install, _workspace_association as association
from vcs_core import _project_storage as project
point, program, *args = sys.argv[1:]
if program == "shepherd":
    from shepherd.cli import main
else:
    from vcs_core.cli import main

def stop(*a, **kw):
    os._exit(78)

if point == "intent":
    install.prepare_locator = stop
elif point == "staged":
    install.publish_locator = stop
elif point in {"visible", "synced"}:
    move = association.rename_exclusive
    def publish(source, target):
        # Only interrupt the final, exclusive claim move. The prepared
        # sibling and private identity have already been synchronized.
        assert source.name.startswith(".claim-")
        sync = os.fsync
        def at_directory(fd):
            assert target.exists() and not source.exists()
            assert os.path.samestat(os.fstat(fd), target.parent.stat())
            if point == "synced":
                sync(fd)
            stop()
        os.fsync = at_directory
        move(source, target)
    association.rename_exclusive = publish
elif point == "claimed":
    project._provision = stop
elif point == "complete":
    complete = install.Setup.complete
    def lost_reply(*a, **kw):
        complete(*a, **kw)
        stop()
    install.Setup.complete = lost_reply
else:
    raise AssertionError(point)
main(["init", *args])
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """One existing worktree whose project and Git history must survive every stop."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    (root / "note").write_bytes(b"original")
    seed_repository(root, split=False)
    return root


def _init(project: Path, home: Path, program: str, *args: str, stop: str = "", refuse: str = "") -> str:
    argv = [Path(sys.executable).with_name(program), "init", *args]
    if stop:
        argv = [sys.executable, "-I", "-c", _STOP, stop, program, *args]
    result = subprocess.run(
        argv,
        cwd=project,
        env={**os.environ, "VCS_CORE_HOME": str(home), "VCS_CORE_CACHE_HOME": str(home.parent / "cache")},
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
        timeout=90,
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    assert result.returncode == (_EXIT if stop else 1 if refuse else 0), (argv, output)
    assert refuse in output, output
    return output


def _record(home: Path) -> dict:
    (path,) = (home / "workspaces").glob("ws-*/installation.json")
    record = json.loads(path.read_bytes())
    assert path.parent.name == record["workspace_id"]
    return record


def _inputs(project: Path) -> dict:
    """Only setup's control directory and its immediate parent can change."""
    return {
        path: row
        for path, row in inventory(project).items()
        if path != Path(".git") and not path.is_relative_to(".git/vcs-core")
    }


def _locator(project: Path) -> Path:
    (locator,) = (project / ".git/vcs-core/projects").glob("[0-9a-f]*")
    return locator


def _admit(project: Path, home: Path, program: str, *, stop: str = "", resume: str = "", refuse: str = "") -> str:
    args = ["--backend", "copy"] if program == SHELL else ["--adopt", "worktree", "--all"]
    if resume:
        args.extend(["--resume", resume])
    return _init(project, home, program, *args, stop=stop, refuse=refuse)


def _verify_complete(project: Path, home: Path, prior: dict) -> None:
    """Plain retries from both clients borrow the one exact completed installation."""
    now = _record(home)
    for key in ("operation_id", "workspace_id", "adoption", "inputs", "original_attachment", "store_path"):
        assert now[key] == prior[key]
    assert now["setup_phase"] == "complete"
    assert now["adoption"] == "worktree"
    assert now["active_attachment"] == prior["original_attachment"]
    locator = _locator(project)
    identifier = now["workspace_id"]
    assert locator.read_bytes() == (identifier + "\n").encode()
    assert now["locator_identity"]["inode"] == locator.stat().st_ino
    if prior["locator_identity"]:
        assert now["locator_identity"] == prior["locator_identity"]
    store = Store.open_existing(now["store_path"])
    assert len(store.filter_effects(effect_type="WorkspaceBaselineAdopt", substrate="filesystem")) == 1
    assert store.read_workspace_file(store.GROUND_REF, "note") == b"original"
    assert read_checkpoint(store._repo)[0] == now["initial_checkpoint"]
    assert now["initial_checkpoint"]
    assert read_materialization_run(store.repo_path) is None
    assert not store.status().commits_ahead
    before = inventory(project.parent)
    for program in (CORE, SHELL):
        output = _init(project, home, program)
        assert identifier in output
        assert "worktree" in output
        assert inventory(project.parent) == before


@pytest.mark.parametrize(
    ("boundary", "phase", "program"),
    [
        ("intent", "intent", SHELL),
        ("staged", "claiming", CORE),
        ("visible", "claiming", SHELL),
        ("synced", "claiming", CORE),
        ("claimed", "claimed", SHELL),
        ("complete", "complete", CORE),
    ],
)
def test_setup_owner_resumes_exactly_once(project: Path, boundary: str, phase: str, program: str) -> None:
    """Terminate the owner on either side of publication and the directory sync."""
    first, second = project.parent / "first", project.parent / "second"
    original = _inputs(project)
    _admit(project, first, program, stop=boundary)
    prior = _record(first)
    assert prior["setup_phase"] == phase
    identifier = prior["workspace_id"]
    assert _inputs(project) == original
    staged = project / ".git/vcs-core/projects" / (".claim-" + identifier)
    assert staged.exists() == (boundary == "staged")
    before = inventory(project.parent)
    if boundary in {"intent", "staged"}:
        assert not list(staged.parent.glob("[0-9a-f]*"))
    else:
        assert _locator(project).read_text() == identifier + "\n"
        for client in (SHELL, CORE):
            message = _admit(project, second, client, refuse="VCS_CORE_HOME")
            assert identifier in message
            assert not second.exists()
            assert inventory(project.parent) == before
    if phase != "complete":
        assert not Path(prior["store_path"]).exists()
        _init(project, first, program, refuse="--resume " + identifier)
        assert inventory(project.parent) == before
        reply = _admit(project, first, program, resume=identifier)
        assert identifier in reply
    _verify_complete(project, first, prior)
    assert _inputs(project) == original


@pytest.mark.parametrize(("owner", "competitor"), [(SHELL, CORE), (CORE, SHELL)])
def test_staged_setup_loses_to_another_home_without_replacing_winner(
    project: Path, owner: str, competitor: str
) -> None:
    """A private operation and its staged sibling confer no right to a competing claim."""
    first, second = project.parent / "first", project.parent / "second"
    _admit(project, first, owner, stop="staged")
    loser = _record(first)
    assert loser["setup_phase"] == "claiming"
    identifier = loser["workspace_id"]
    private = inventory(first)
    _admit(project, second, competitor)
    winner = _record(second)
    assert winner["workspace_id"] != identifier
    assert inventory(first) == private
    occupied = inventory(project), inventory(second)
    for program in (owner, competitor):
        _admit(project, first, program, resume=identifier, refuse="different workspace setup")
        assert inventory(first) == private
        assert (inventory(project), inventory(second)) == occupied
    for program in (owner, competitor):
        assert identifier in _init(project, first, program, "--retire-setup", identifier)
        assert _record(first)["setup_phase"] == "retired"
        assert not Path(loser["store_path"]).exists()
        assert (inventory(project), inventory(second)) == occupied
    _verify_complete(project, second, winner)


def test_incomplete_or_lost_locator_never_allows_reprovisioning(project: Path) -> None:
    """A damaged locator or unknown publication history cannot prove ownership."""
    first, second = project.parent / "first", project.parent / "second"
    _admit(project, first, SHELL, stop="visible")
    pending = _record(first)
    identifier = pending["workspace_id"]
    locator = _locator(project)
    parked = project.parent / "original-claim"
    locator.rename(parked)
    before = inventory(project.parent)
    for program in (CORE, SHELL):
        _admit(project, first, program, resume=identifier, refuse="cannot prove")
        _init(project, first, program, "--retire-setup", identifier, refuse="uncertain")
        assert inventory(project.parent) == before
    for data, foreign_error, owner_error in (
        (b"", "locator", "locator"),
        (identifier[:11].encode(), "locator", "locator"),
        (b"ws-" + b"0" * 32 + b"\n", "VCS_CORE_HOME", "different workspace setup"),
        # The exact same opaque ID in a different inode is still not the
        # file whose ownership was recorded before publication.
        (parked.read_bytes(), "VCS_CORE_HOME", "conflicting workspace claim"),
    ):
        locator.write_bytes(data)
        before = inventory(project.parent)
        for program in (SHELL, CORE):
            _admit(project, second, program, refuse=foreign_error)
            _admit(project, first, program, resume=identifier, refuse=owner_error)
            assert inventory(project.parent) == before
        locator.unlink()
    parked.rename(locator)
    note = project / "note"
    note.write_bytes(b"changed after preflight")
    before = inventory(project.parent)
    _admit(project, first, SHELL, resume=identifier, refuse="inputs or adoption mode changed")
    assert not Path(pending["store_path"]).exists()
    assert inventory(project.parent) == before
    note.write_bytes(b"original")
    _admit(project, first, CORE, resume=identifier)
    _verify_complete(project, first, pending)
