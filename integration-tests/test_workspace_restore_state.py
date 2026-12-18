"""Bounded real-copy histories with a mandatory loss and retirement prefix."""

# under-test: vcs_core._restore_protocol
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pygit2
import pytest
from click.testing import CliRunner
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from shepherd.cli import main
from shepherd_dialect.host_bootstrap import initialize_workspace
from shepherd_dialect.workspace_control import WorkspaceControlError
from shepherd_dialect.workspace_control.session import execution_core
from vcs_core import ActivationError
from vcs_core import _restore_protocol as protocol
from vcs_core.runtime_api import detached_core, workspace_info
from workspace_index_observation import inventory as _inventory
from workspace_index_observation import preserved, seed_repository

import shepherd as sp


class RestoreMachine(RuleBasedStateMachine):
    """Exercise production restore and retirement under generated decisions and repeated losses."""

    def __init__(self) -> None:
        super().__init__()
        self.area = tempfile.TemporaryDirectory(prefix="workspace-law-")
        self.root = Path(self.area.name).resolve()
        self.env = pytest.MonkeyPatch()
        self.env.setenv("VCS_CORE_HOME", str(self.root / "history"))
        self.env.setenv("VCS_CORE_CACHE_HOME", str(self.root / "cache"))
        self.env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        self.env.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        self.project = self.root / "project"
        self.store = self.project
        self.identifier = ""
        self.active: str | None = None
        self.retired: dict[str, dict] = {}
        self.attached: set[str] = set()
        self.outputs: dict[str, str] = {}
        self.selected = "original"
        self.pending: str | None = None
        self.sequence = 0

    def _command(self, *args: str, refused: bool = False) -> dict:
        result = CliRunner().invoke(main, ["workspace", args[0], self.identifier, *args[1:], "--json"])
        if refused:
            assert result.exit_code != 0
            assert "phase stop" in result.output, (result.exception, result.output)
            return {}
        assert result.exit_code == 0, (result.exception, result.output)
        return json.loads(result.output)

    def _observe(self, state: str) -> dict:
        # History and independent rights survive loss. Listing and detailed review
        # (including each trace) must leave the checkout, home, cursors and pins alone.
        with preserved(self.root, self.project):
            info = self._command("info")
        assert info["workspace_id"] == self.identifier
        assert info["state"] == state
        assert set(info["runs"]) == set(self.outputs)
        assert set(info["pending_runs"]) == {key for key, value in self.outputs.items() if value == "unconsumed"}
        assert info["attachment_id"] == self.active
        return info

    def _cursor(self) -> tuple[str, str]:
        checkpoint = workspace_info(self.identifier)["checkpoint"]
        return str(checkpoint), str(pygit2.Repository(self.store).references["refs/vcscore/materialized"].target)

    def _restore(self, *, retire: bool) -> None:
        old = self.project
        self.sequence += 1
        destination = self.root / f"checkout-{self.sequence}"
        shutil.rmtree(old)
        self._observe("detached")
        if retire:
            failed = self.root / f"lost-{self.sequence}"
            before = self._cursor()
            # Enter physical rendering with verified input protection, but stop
            # before any file. No cursor can acknowledge the unverified result.
            with patch.object(protocol, "render_restore", side_effect=RuntimeError("phase stop")):
                self._command("restore", str(failed), refused=True)
            info = self._observe("restoring")
            assert self._cursor() == before
            attempt = info["attempt_id"]
            run = protocol.read_materialization_run(str(self.store))
            assert run is not None
            assert run.session_id == self.identifier
            assert run.run_id == attempt
            assert not run.completed_unit_ids
            (unit,) = run.planned_unit_ids
            frozen = protocol.restore_workspace_input(pygit2.Repository(self.store), run.unit_state[unit])
            assert frozen.unit_id == unit
            assert frozen.identity["restore"] is True
            assert frozen.identity["attachment_id"] not in self.attached
            parked = self.root / f"parked-{self.sequence}"
            failed.rename(parked)
            retired = self._command("restore", "--retire-attempt", attempt)
            assert retired["disposition"] == "retired"
            assert retired["attachment_id"] == frozen.identity["attachment_id"]
            self.retired[attempt] = retired
            self.active = None
            assert self._cursor() == before
            assert protocol.read_materialization_run(str(self.store)) is None
            self._observe("detached")
            parked.rename(failed)

        result = self._command("restore", str(destination))
        assert result["disposition"] == "published"
        assert result["attachment_id"] not in self.attached
        assert result["attempt_id"] not in self.retired
        self.active = result["attachment_id"]
        self.attached.add(self.active)
        self.project = destination
        assert self._command("restore", str(destination)) == result
        assert (destination / "note").read_text() == self.selected

    def _proposal(self, value: str) -> None:
        assert self.pending is None
        with sp.open(self.project, backend="copy") as ws:
            candidate = ws.edit("note", value)
            self.outputs[candidate.run_ref] = "unconsumed"
            self.pending = candidate.run_ref

    def _decide(self, action: str) -> None:
        assert self.pending is not None
        with sp.open(self.project, backend="copy") as ws:
            item = ws.runs[self.pending]
            before = self._cursor()
            if action == "select":
                self.selected = item.read_text("note")
                item.select()
            else:
                item.discard()
            with pytest.raises(WorkspaceControlError, match="unconsumed"):
                item.output().release()
            self.outputs[self.pending] = "selected" if action == "select" else "discarded"
            self.pending = None
            assert self._cursor() == before

    @initialize(initial=st.sampled_from(["雪", "edited"]))
    def setup(self, initial: str) -> None:
        """Always reach a complete interrupted restore and retirement, regardless of generated order."""
        self.project.mkdir()
        (self.project / "note").write_text(self.selected)
        seed_repository(self.project, split=True)
        with preserved(self.project, self.project, setup=True):
            setup = initialize_workspace(self.project, adopt="worktree", require_git=True)
        assert setup.workspace_id
        self.identifier = setup.workspace_id
        info = workspace_info(self.identifier)
        self.store = Path(str(info["store_path"]))
        self.active = str(info["attachment_id"])
        self.attached.add(self.active)
        self._observe("attached")
        self._proposal(initial)
        self._decide("select")
        self.push()
        self._proposal("protected")
        self._restore(retire=True)

    @precondition(lambda self: self.pending is None)
    @rule(value=st.sampled_from(["first", "second", "🍂"]))
    def propose(self, value: str) -> None:
        """Leave one outstanding proposal across later physical transitions."""
        self._proposal(value)

    @precondition(lambda self: self.pending is not None)
    @rule(action=st.sampled_from(["discard", "select"]))
    def decide(self, action: str) -> None:
        """Only a single decision can become durable."""
        self._decide(action)

    @rule()
    def push(self) -> None:
        """Verify selected bytes and a physical no-op on the second push."""
        with sp.open(self.project, backend="copy") as ws:
            ws.mg.push()
            note = self.project / "note"
            assert note.read_text() == self.selected
            before = note.stat()
            assert ws.mg.push().total_operations == 0
            assert note.stat().st_mtime_ns == before.st_mtime_ns
            assert note.stat().st_ino == before.st_ino

    @rule(retire=st.booleans())
    def lose_and_restore(self, retire: bool) -> None:
        """Recover to a new path and never reuse an attachment."""
        self._restore(retire=retire)

    @invariant()
    def history_and_authority(self) -> None:
        """Compare ownership, reports, rights and durable receipts after every generated action."""
        info = self._observe("attached")
        assert Path(info["path"]) == self.project
        assert info["attachment_id"] in self.attached
        assert not info["recovery"]
        with preserved(self.root, self.project), sp.open(self.project, activate=False) as ws:
            assert ws.ref.id == self.identifier
            assert ws.read_text("note") == self.selected
            for run_id, expected in self.outputs.items():
                assert ws.runs[run_id].output_state == expected
        for attempt, receipt in self.retired.items():
            # Returning the reserved directory cannot restore old authority,
            # even after later successful operations reuse the active ledger.
            assert receipt["attachment_id"] not in self.attached
            before = self._cursor()
            assert self._command("restore", "--retire-attempt", attempt) == receipt
            assert self._cursor() == before
            with pytest.raises((RuntimeError, ValueError)):
                sp.open(receipt["path"], activate=False)

    def teardown(self) -> None:
        self.env.undo()
        self.area.cleanup()


TestRestoreHistory = RestoreMachine.TestCase
TestRestoreHistory.settings = settings(max_examples=2, stateful_step_count=4, deadline=None, derandomize=True)


_STOP = """
import os, sys
from shepherd.cli import main
from vcs_core import _restore_protocol as protocol
from vcs_core.store import Store
point, *arguments = sys.argv[1:]
owner, field = {
    "intent": (protocol, "_prepare"),
    "staged": (protocol, "rename_exclusive"),
    "moved": (protocol, "rename_exclusive"),
    "reserved": (protocol, "_publish"),
    "files": (protocol, "render_restore"),
    "checkpoint": (Store, "_advance_materialized_to"),
    "locator": (protocol, "publish_locator"),
    "terminal": (protocol, "_finish"),
    "cleanup": (protocol, "clear_materialization_run"),
}[point]
original = getattr(owner, field)
def die(*args, **kwargs):
    if point in {"moved", "locator"}:
        original(*args, **kwargs)
    os._exit(78)
setattr(owner, field, die)
main(arguments)
"""


class PendingRestore:
    """One real installation with two undecided proposals and no selected file delta."""

    def __init__(self, root: Path, env: pytest.MonkeyPatch) -> None:
        self.root = root
        env.setenv("VCS_CORE_HOME", str(root / "history"))
        env.setenv("VCS_CORE_CACHE_HOME", str(root / "cache"))
        self.old = root / "old"
        self.old.mkdir()
        (self.old / "note").write_bytes(b"base")
        (self.old / "driver.py").write_bytes(b"# base\r\n")
        setup = initialize_workspace(self.old, adopt="worktree", init_git=True, require_git=True)
        assert setup.workspace_id
        self.identifier = setup.workspace_id
        self.store = Path(str(workspace_info(self.identifier)["store_path"]))
        (self.old / "driver.py").write_bytes(b"# captured\r\n")
        with sp.open(self.old, backend="copy") as ws:
            basis = ws.git_repo()
            self.caller = ws.edit("note", "caller", repo=basis).run_ref
            self.local = ws.edit("driver.py", sp.FROM_CHECKOUT, repo=basis).run_ref
            self.world = ws.mg.world_oid()
        self.stale, _ = execution_core(self.old, "copy")
        self.retirements: dict[str, dict] = {}
        shutil.rmtree(self.old)
        self.history()

    def history(self) -> None:
        with sp.ShepherdWorkspace._inspection(detached_core(self.identifier, substrates=[])) as ws:
            assert ws.mg.world_oid() == self.world
            for identifier, name, expected in (
                (self.caller, "note", "caller"),
                (self.local, "driver.py", "# captured\r\n"),
            ):
                run = ws.runs[identifier]
                assert run.trace().run_ref == identifier
                assert run.read_text(name) == expected
                assert run.output_state == "unconsumed"

    def cursor(self) -> tuple[str, str]:
        current = workspace_info(self.identifier)
        scalar = pygit2.Repository(self.store).references["refs/vcscore/materialized"]
        return str(current["checkpoint"]), str(scalar.target)

    def restore(self, *args: str | Path, stop: str = "", refuse: bool = False) -> dict:
        command = ["workspace", "restore", self.identifier, *args, "--json"]
        prefix = [sys.executable, "-I", "-c", _STOP, stop] if stop else [Path(sys.executable).with_name("shepherd")]
        result = subprocess.run(
            [*prefix, *command], cwd=self.root, timeout=90, text=True, capture_output=True, check=False
        )
        if stop:
            assert result.returncode == 78, result.stdout + result.stderr
            self.history()
            return workspace_info(self.identifier)
        if refuse:
            assert result.returncode != 0
            assert "Traceback" not in result.stderr
            return {}
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def retry_old(self) -> None:
        before = _inventory(self.root)
        for attempt, saved in self.retirements.items():
            assert self.restore("--retire-attempt", attempt) == saved
        assert _inventory(self.root) == before

    def retire(self, attempt: str, *, reason: str, interrupt: bool) -> None:
        args = ("--retire-attempt", attempt)
        before = self.cursor()
        self.restore("--retire-attempt", attempt[:-1], refuse=True)
        if interrupt:
            for stop in ("terminal", "cleanup"):
                self.restore(*args, stop=stop)
                blocked = self.root / "too-early"
                self.restore(blocked, refuse=True)
                assert not blocked.exists()
                assert self.cursor() == before
                run = protocol.read_materialization_run(str(self.store))
                assert run is not None
                assert run.run_id == attempt
        receipt = self.restore(*args)
        assert "preserved history and project files" in receipt["preserved"]
        assert f"shepherd workspace restore {self.identifier} NEW_DIRECTORY" in receipt["next"]
        assert receipt["reason"] == reason
        assert receipt["attempt_id"] == attempt
        assert receipt["workspace_id"] == self.identifier
        assert receipt["disposition"] == "retired"
        self.retirements[attempt] = receipt
        assert self.cursor() == before
        assert protocol.read_materialization_run(str(self.store)) is None
        self.retry_old()
        self.history()

    def finish(self) -> None:
        destination = self.root / "new"
        checkpoint = self.restore(destination, stop="checkpoint")
        self.retry_old()
        current = self.cursor()
        assert (destination / "note").read_bytes() == b"base"
        assert (destination / "driver.py").read_bytes() == b"# base\r\n"
        # Lose the publication reply. Exact retry must complete cleanup only.
        published = self.restore(destination, stop="terminal")
        assert published["attempt_id"] == checkpoint["attempt_id"]
        before = _inventory(destination)
        result = self.restore(destination)
        assert result["attempt_id"] == checkpoint["attempt_id"]
        assert result["attachment_id"] not in {row["attachment_id"] for row in self.retirements.values()}
        assert self.cursor()[0] == current[0]
        after = _inventory(destination)
        for path in (Path("driver.py"), Path("note")):
            assert before[path] == after[path]
        assert self.restore(destination) == result
        self.restore("--retire-attempt", result["attempt_id"], refuse=True)
        self.retry_old()
        with pytest.raises(ActivationError, match="detached or has moved"):
            self.stale.activate()
        # Return even a full copy of the new Git locator to the old path.
        # Neither an already-constructed writer nor a new client can inherit it.
        shutil.copytree(destination, self.old)
        before = _inventory(self.old)
        with pytest.raises(ActivationError, match="detached or has moved"):
            self.stale.activate()
        with pytest.raises(RuntimeError):
            sp.open(self.old, backend="copy")
        assert _inventory(self.old) == before
        self.history()
        with sp.open(destination, backend="copy") as ws:
            ws.runs[self.caller].select()
            ws.runs[self.local].apply()
        with sp.open(destination, backend="copy") as ws:
            for identifier in (self.caller, self.local):
                with pytest.raises(WorkspaceControlError, match="unconsumed"):
                    ws.runs[identifier].discard()
            ws.mg.push()
            assert (destination / "note").read_text() == "caller"
            assert (destination / "driver.py").read_bytes() == b"# captured\r\n"
            assert ws.mg.push().total_operations == 0
            ws.edit("after", "continued").select()
            ws.mg.push()
            assert (destination / "after").read_text() == "continued"
        shutil.rmtree(destination)
        self.restore("--retire-attempt", result["attempt_id"], refuse=True)


def test_pending_origins_survive_competing_retirement_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Retire at four physical boundaries. Retry A during B and C and after later publication."""
    fixture = PendingRestore(tmp_path, monkeypatch)
    for point in ("reserved", "checkpoint", "files", "locator"):
        dest = tmp_path / point
        baseline = fixture.cursor()
        attempt = fixture.restore(dest, stop=point)["attempt_id"]
        current = fixture.cursor()
        if point in {"reserved", "files"}:
            assert current == baseline
        else:
            assert current[0] != baseline[0]
        if point == "checkpoint":
            assert current[1] == baseline[1]
        fixture.retry_old()
        fixture.restore("--retire-attempt", attempt, refuse=True)
        parked = tmp_path / ("parked-" + point)
        dest.rename(parked)
        fixture.retire(attempt, reason="lost", interrupt=point == "checkpoint")
        parked.rename(dest)
        before = _inventory(dest)
        fixture.restore(dest, refuse=True)
        with pytest.raises(RuntimeError):
            sp.open(dest, backend="copy")
        assert _inventory(dest) == before
        if point == "locator":
            # The issued locator alone cannot recover authority even if the
            # retired reservation marker subsequently disappears.
            (dest / ".git/vcs-core/pending-restore").unlink()
            with pytest.raises(RuntimeError):
                sp.open(dest, backend="copy")
    fixture.finish()


def test_unused_attempts_preserve_occupants_and_both_decisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Account for A's staging using only A's evidence even when X belongs to another home."""
    fixture = PendingRestore(tmp_path, monkeypatch)
    for point, managed in (("intent", True), ("intent", False), ("staged", True), ("moved", False)):
        dest = tmp_path / f"{point}-{managed}"
        previous = fixture.cursor()
        attempt = fixture.restore(dest, stop=point)["attempt_id"]
        staging = tmp_path / f".vcs-core-restore-{attempt}"
        if point == "intent":
            assert protocol.read_materialization_run(str(fixture.store)) is None
            assert not staging.exists()
        elif point == "moved":
            # Losing the move response does not prove that staging was unused.
            fixture.restore("--retire-attempt", attempt, refuse=True)
            unaccounted = tmp_path / "unaccounted"
            dest.rename(unaccounted)
            fixture.restore("--retire-attempt", attempt, refuse=True)
            fixture.restore(dest, refuse=True)
            unaccounted.rename(staging)
        if point != "intent":
            assert (staging / ".git/vcs-core/pending-restore").read_text() == attempt
        assert not dest.exists()
        dest.mkdir()
        (dest / "owned").write_bytes(b"untouched")
        if managed:
            with monkeypatch.context() as second:
                second.setenv("VCS_CORE_HOME", str(tmp_path / "other-home"))
                owner = initialize_workspace(dest, adopt="worktree", require_git=True, init_git=True)
                assert owner.workspace_id != fixture.identifier
        before = _inventory(dest)
        fixture.restore(dest, refuse=True)
        fixture.retire(attempt, reason="unused", interrupt=point == "staged")
        assert _inventory(dest) == before
        assert fixture.cursor() == previous
        assert not staging.exists()

    # Once permission to render has been recorded, returning the same directory
    # to its staging name cannot make it eligible for unused retirement again.
    destination = tmp_path / "granted"
    attempt = fixture.restore(destination, stop="files")["attempt_id"]
    staging = tmp_path / f".vcs-core-restore-{attempt}"
    destination.rename(staging)
    before = _inventory(staging)
    fixture.restore("--retire-attempt", attempt, refuse=True)
    assert _inventory(staging) == before
    staging.rename(tmp_path / "lost-reservation")
    fixture.retire(attempt, reason="lost", interrupt=False)
    fixture.finish()


@pytest.mark.parametrize("retire_first", [False, True])
def test_resume_and_retirement_are_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_first: bool
) -> None:
    """Race both commands on the same eligible attempt while its owner holds the namespace."""
    fixture = PendingRestore(tmp_path, monkeypatch)
    dest = tmp_path / "restored"
    info = fixture.restore(dest, stop="staged")
    attempt = info["attempt_id"]
    assert info["restore"]["eligible_reason"] == "unused"
    common = ["workspace", "restore", fixture.identifier]
    resume = [str(dest), "--json"]
    retire = ["--retire-attempt", attempt, "--json"]
    winner, contender = (retire, resume) if retire_first else (resume, retire)
    point = "_retire" if retire_first else "_stage"
    proceed = getattr(protocol, point)
    observed = []

    def compete(*args, **kwargs):
        before = _inventory(tmp_path)
        peer = subprocess.run(
            [Path(sys.executable).with_name("shepherd"), *common, *contender],
            text=True,
            capture_output=True,
            cwd=tmp_path,
            check=False,
            timeout=40,
        )
        assert peer.returncode != 0
        assert "busy" in (peer.stdout + peer.stderr).lower(), peer
        assert "Traceback" not in peer.stderr
        assert _inventory(tmp_path) == before
        observed.append(attempt)
        return proceed(*args, **kwargs)

    with patch.object(protocol, point, compete):
        result = CliRunner().invoke(main, [*common, *winner])
    assert result.exit_code == 0, (result.output, result.exception)
    assert observed == [attempt]
    receipt = json.loads(result.output)
    assert receipt["attempt_id"] == attempt
    assert receipt["disposition"] == ("retired" if retire_first else "published")
    assert fixture.restore(*winner[:-1]) == receipt
    if retire_first:
        assert not dest.exists()
        assert fixture.restore(dest)["attempt_id"] != attempt
    else:
        fixture.restore("--retire-attempt", attempt, refuse=True)
    assert (dest / "note").read_bytes() == b"base"
    with sp.open(dest, backend="copy", activate=False) as reader:
        assert reader.ref.id == fixture.identifier
        for run in (fixture.caller, fixture.local):
            assert reader.runs[run].output_state == "unconsumed"
