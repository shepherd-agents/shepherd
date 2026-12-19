# under-test: vcs_core._installation
"""Real installation records, process interruption and checkout identity."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from vcs_core import Store
from vcs_core import _installation as installations


def _git(project: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        check=True,
        capture_output=True,
        timeout=15,
    )


def _project(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "--template=")
    (path / "tracked").write_text("one")
    return path


def _finish(project: Path, *, resume: str | None = None) -> installations.ResolvedInstallation:
    with installations.setup_installation(project, adoption=None, inputs="none", resume=resume) as setup:
        if setup.existing:
            return setup.installation
        path = setup.installation.store_path
        store = Store(str(path))
        if store.is_empty:
            store.create_root_commit()
        return setup.complete(None)


def _inventory(root: Path) -> dict[Path, tuple[int, int, bytes | None]]:
    return {
        path.relative_to(root): (
            path.stat().st_ino,
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def test_inert_lookup_and_detached_inspection(tmp_path: Path) -> None:
    project = _project(tmp_path / "project")
    assert installations.resolve_installation(project) is None
    assert installations.list_installations() == ()
    assert not installations.data_home().exists()
    completed = _finish(project)
    attachment = completed.attachment
    assert attachment is not None
    assert attachment.project == project
    assert not (project / ".vcscore").exists()
    assert not (completed.root / "session.lock").exists()
    assert _finish(project).workspace_id == completed.workspace_id
    for locator in (project / ".git/vcs-core/projects").iterdir():
        assert locator.read_text() == f"{completed.workspace_id}\n"
    _git(project, "add", "tracked")
    _git(project, "commit", "-qm", "baseline")
    _git(project, "checkout", "-qb", "new-branch")
    assert installations.resolve_installation(project) == completed
    shutil.rmtree(project)
    home = completed.data_home
    for path in (home, home / "workspaces", completed.root):
        path.chmod(0o500)
    try:
        before = _inventory(home)
        opened = installations.open_installation(completed.workspace_id)
        assert opened.attachment is None
        assert opened.record == completed.record
        assert installations.list_installations() == (opened,)
        assert _inventory(home) == before
    finally:
        for path in (home, home / "workspaces", completed.root):
            path.chmod(0o700)


def test_distinct_prefixes_stop_enclosing_lookup_at_damage(tmp_path: Path) -> None:
    project = _project(tmp_path / "repo")
    child = project / "child"
    child.mkdir()
    nested = child / "nested"
    nested.mkdir()
    outer = _finish(project)
    assert installations.resolve_installation(nested) is None
    assert installations.resolve_installation(nested, enclosing=True) == outer
    inner = _finish(child)
    assert inner.workspace_id != outer.workspace_id
    assert installations.resolve_installation(nested, enclosing=True) == inner
    location = installations.discover_workspace(child)
    assert location is not None
    location.locator.write_bytes(b"")
    with pytest.raises(installations.InstallationError, match="incomplete"):
        installations.resolve_installation(nested, enclosing=True)
    location.locator.unlink()
    with pytest.raises(installations.InstallationError, match="lost"):
        installations.resolve_installation(nested, enclosing=True)
    assert installations.resolve_installation(project) == outer


def test_copied_project_and_replaced_project_are_not_authority(tmp_path: Path) -> None:
    project = _project(tmp_path / "repo")
    done = _finish(project)
    copy = tmp_path / "copy"
    shutil.copytree(project, copy)
    with pytest.raises(installations.InstallationError, match="replaced"):
        installations.resolve_installation(copy)
    project.rename(tmp_path / "original")
    copy.rename(project)
    with pytest.raises(installations.InstallationError, match="replaced"):
        installations.resolve_installation(project)
    assert installations.open_installation(done.workspace_id).record == done.record


def test_linked_worktree_uses_own_admin_and_locator(tmp_path: Path) -> None:
    project = _project(tmp_path / "repo")
    _git(project, "add", "tracked")
    _git(project, "commit", "-qm", "baseline")
    primary = _finish(project)
    linked = tmp_path / "linked"
    _git(project, "worktree", "add", "--detach", str(linked))
    assert installations.resolve_installation(linked) is None
    other = _finish(linked)
    assert other.attachment is not None
    assert primary.attachment is not None
    assert other.workspace_id != primary.workspace_id
    assert other.attachment.git_dir != primary.attachment.git_dir
    assert other.attachment.common_dir == primary.attachment.common_dir
    assert installations.resolve_installation(project) == primary
    assert installations.resolve_installation(linked) == other


def test_physical_prefix_survives_git_unicode_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path / "repo")
    prefix = project / "caf\u0065\u0301"
    prefix.mkdir()
    _git(project, "config", "core.precomposeUnicode", "false")
    item = _finish(prefix)
    _git(project, "config", "core.precomposeUnicode", "true")
    assert installations.resolve_installation(prefix) == item
    composed = project / "Caf\u00e9"
    if composed.exists():
        assert installations.resolve_installation(composed) == item
    monkeypatch.setenv(installations.DATA_HOME_ENV, str(tmp_path / "competitor"))
    with pytest.raises(installations.InstallationError, match="unavailable"):
        _finish(prefix)
    assert not (tmp_path / "competitor").exists()


def test_no_admission_on_unsafe_home_or_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path / "repo")
    cache = tmp_path / "cache"
    monkeypatch.setenv("VCS_CORE_CACHE_HOME", str(cache))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path)
    for candidate in (
        "relative",
        project / ".private",
        linked,
        cache / "nested",
        tmp_path,
        tmp_path / "vcs-core-overlay" / "x",
    ):
        monkeypatch.setenv(installations.DATA_HOME_ENV, str(candidate))
        with pytest.raises(installations.InstallationError):
            installations.data_home()
    home = tmp_path / "private"
    monkeypatch.setenv(installations.DATA_HOME_ENV, str(home))
    assert installations.data_home() == home
    assert not home.exists()
    monkeypatch.setenv("GIT_DIR", str(project / ".git"))
    with pytest.raises(installations.InstallationError, match="GIT_DIR"):
        _finish(project)
    assert not home.exists()


def test_reject_wrong_home_copied_store_and_ground_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path / "repo")
    done = _finish(project)
    alternate = tmp_path / "elsewhere"
    shutil.copytree(done.data_home, alternate)
    with monkeypatch.context() as env:
        env.setenv(installations.DATA_HOME_ENV, str(alternate))
        with pytest.raises(installations.InstallationError, match="moved"):
            installations.resolve_installation(project)
    identity = done.store_path / "identity.json"
    payload = json.loads(identity.read_text())
    payload["ground_world_id"] = "different"
    identity.write_text(json.dumps(payload))
    with pytest.raises(installations.InstallationError, match="ground identity"):
        installations.resolve_installation(project)


def test_changed_preflight_and_pending_restore_block_all_prefixes(tmp_path: Path) -> None:
    project = _project(tmp_path / "repo")
    prefix = project / "child"
    prefix.mkdir()
    with (
        pytest.raises(installations.InstallationError, match="repeat preflight"),
        installations.setup_installation(project, adoption="worktree", inputs="start", verify_inputs=lambda: "changed"),
    ):
        pytest.fail("changed setup admitted")
    assert not installations.data_home().exists()
    marker = project / ".git/vcs-core/pending-restore"
    marker.write_bytes(b"")
    for candidate in (project, prefix):
        with pytest.raises(installations.InstallationError, match="incomplete workspace restore"):
            _finish(candidate)
    assert marker.read_bytes() == b""
    assert not installations.data_home().exists()


def test_cannot_reuse_captured_maintenance_after_lock_release(tmp_path: Path) -> None:
    done = _finish(_project(tmp_path / "repo"))
    with (
        installations.maintain_installation(done.workspace_id) as owner,
        pytest.raises(installations.InstallationError, match="identity"),
    ):
        owner.update(workspace_id="ws-" + "f" * 32)
    with pytest.raises(installations.InstallationError, match="ownership"):
        owner.update(pending_restore={"slot": 1})


_PROCESS = """
import os,sys
from pathlib import Path
from vcs_core import Store, _installation as control, _workspace_association as association
project=Path(sys.argv[1])
stop=sys.argv[2]
def interrupt(name):
    if name==stop:
        os._exit(21)
prepare=control.prepare_locator
def stage(*args, **kwargs):
    interrupt("before-stage")
    value=prepare(*args, **kwargs)
    interrupt("after-stage")
    return value
control.prepare_locator=stage
publish=control.publish_locator
def claim(*args, **kwargs):
    interrupt("before-claim")
    publish(*args, **kwargs)
    interrupt("after-claim")
control.publish_locator=claim
move=association.rename_exclusive
def move_then_exit(source, destination):
    if stop=="before-sync":
        os.fsync=lambda fd: os._exit(21)
    move(source,destination)
association.rename_exclusive=move_then_exit
with control.setup_installation(project,adoption=None,inputs="none",resume=sys.argv[3] or None) as setup:
    if not setup.existing:
        interrupt("after-sync")
        store=Store(str(setup.installation.store_path))
        if store.is_empty:
            store.create_root_commit()
        interrupt("before-completion")
        setup.complete(None)
        interrupt("reply-lost")
    print(setup.installation.workspace_id)
"""


def _run(project: Path, *, stop: str = "", resume: str = "") -> str:
    result = subprocess.run(
        [sys.executable, "-c", _PROCESS, str(project), stop, resume],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == (21 if stop else 0), result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize(
    "stop",
    [
        "before-stage",
        "after-stage",
        "before-claim",
        "before-sync",
        "after-claim",
        "after-sync",
        "before-completion",
        "reply-lost",
    ],
)
def test_loss_and_two_fresh_process_retries(tmp_path: Path, stop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path / "repo")
    _run(project, stop=stop)
    (interrupted,) = installations.list_installations()
    workspace_id = interrupted.workspace_id
    if stop not in ("before-stage", "after-stage", "before-claim"):
        with monkeypatch.context() as env:
            env.setenv(installations.DATA_HOME_ENV, str(tmp_path / "competitor"))
            with pytest.raises(installations.InstallationError, match="unavailable"):
                _finish(project)
            assert not (tmp_path / "competitor").exists()
    if stop != "reply-lost":
        with pytest.raises(installations.InstallationError, match="setup is"):
            installations.resolve_installation(project)
    assert _run(project, resume=workspace_id if stop != "reply-lost" else "") == workspace_id
    before = _inventory(interrupted.data_home)
    assert _run(project) == workspace_id
    assert _inventory(interrupted.data_home) == before
    assert installations.resolve_installation(project).record.setup_phase == "complete"


def test_loser_can_retire_unused_intent_without_touching_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path / "repo")
    _run(project, stop="before-claim")
    (loser,) = installations.list_installations()
    with monkeypatch.context() as env:
        env.setenv(installations.DATA_HOME_ENV, str(tmp_path / "winner"))
        winner = _finish(project)
    before = _inventory(project)
    with pytest.raises(installations.InstallationError, match="different workspace setup"):
        _finish(project, resume=loser.workspace_id)
    assert installations.retire_setup(loser.workspace_id).record.setup_phase == "retired"
    assert _inventory(project) == before
    monkeypatch.setenv(installations.DATA_HOME_ENV, str(tmp_path / "winner"))
    assert installations.resolve_installation(project) == winner


class InstallationMachine(RuleBasedStateMachine):
    """Exercise real claims, reopening, lost locators and durable detached reads."""

    def __init__(self) -> None:
        super().__init__()
        self.area = tempfile.TemporaryDirectory()
        root = Path(self.area.name)
        self.env = pytest.MonkeyPatch()
        self.env.setenv(installations.DATA_HOME_ENV, str(root / "private"))
        self.project = _project(root / "repo")
        self.done = _finish(self.project)
        self.lost = False

    @precondition(lambda self: not self.lost)
    @rule()
    def retry(self) -> None:
        assert _finish(self.project) == self.done

    @precondition(lambda self: not self.lost)
    @rule()
    def lose(self) -> None:
        self.project.rename(self.project.with_name("moved"))
        self.lost = True

    @rule()
    def inspect(self) -> None:
        before = _inventory(self.done.data_home)
        assert installations.open_installation(self.done.workspace_id).attachment is None
        assert _inventory(self.done.data_home) == before

    @invariant()
    def history_and_attachment(self) -> None:
        assert installations.list_installations() == (installations.open_installation(self.done.workspace_id),)
        if not self.lost:
            assert installations.resolve_installation(self.project) == self.done
        else:
            with pytest.raises(installations.InstallationError, match=r"moved|replaced"):
                installations.resolve_installation(self.project.with_name("moved"))

    def teardown(self) -> None:
        self.env.undo()
        self.area.cleanup()


TestInstallation = InstallationMachine.TestCase
TestInstallation.settings = settings(max_examples=4, stateful_step_count=5, deadline=None)


def test_claim_scan_isolates_foreign_schema_and_vanished_neighbors_while_failing_closed_on_corrupt_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv(installations.DATA_HOME_ENV, str(home))
    first = _project(tmp_path / "first")
    sub = first / "sub"
    sub.mkdir()
    done = _finish(first)

    # Inject a future-schema neighbor (e.g. from a later pre-1.0 version).
    future_id = "ws-" + "f" * 32
    future_root = home / "workspaces" / future_id
    future_root.mkdir(mode=0o700)
    (future_root / "installation.json").write_text(json.dumps({"version": 99, "workspace_id": future_id}) + "\n")
    (future_root / "installation.json").chmod(0o600)

    # Direct inspection still fails closed on the unsupported schema.
    with pytest.raises(installations.InstallationError, match=future_id):
        installations.open_installation(future_id)

    # Unrelated fresh setup and enclosing discovery ignore the unsupported schema neighbor.
    second = _project(tmp_path / "second")
    assert installations.resolve_installation(second) is None
    assert installations.resolve_installation(sub, enclosing=True) == done
    second_done = _finish(second)
    assert second_done.workspace_id != done.workspace_id

    # Simulate a peer disposal removing an entry after installation_ids() observed it.
    vanished_id = "ws-" + "e" * 32
    real_ids = installations.installation_ids
    monkeypatch.setattr(installations, "installation_ids", lambda: (*real_ids(), vanished_id))
    third = _project(tmp_path / "third")
    assert installations.resolve_installation(third) is None
    monkeypatch.setattr(installations, "installation_ids", real_ids)

    # A corrupt or missing-JSON v1 record must still fail closed.
    corrupt_id = "ws-" + "c" * 32
    corrupt_root = home / "workspaces" / corrupt_id
    corrupt_root.mkdir(mode=0o700)
    (corrupt_root / "installation.json").write_text(json.dumps({"version": 1, "workspace_id": corrupt_id}) + "\n")
    (corrupt_root / "installation.json").chmod(0o600)
    with pytest.raises(installations.InstallationError, match=corrupt_id):
        installations.resolve_installation(third)
    (corrupt_root / "installation.json").unlink()
    with pytest.raises(installations.InstallationError, match=corrupt_id):
        installations.resolve_installation(third)
