"""Exercise installed checkout recovery and local edits on a disposable Python 3.12 client.

On Linux use the existing tmpfs as the checkout device. The installation, cache
and interpreter stay on ordinary storage. Faults terminate only a test child
running an installed restore or checkout command.
"""

# ruff: noqa: INP001
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import vcs_core
from vcs_core.runtime_api import repository_path
from vcs_core.store import Store
from vcs_core.testing import read_checkpoint, read_materialization_run, read_retained_output_settlement

import shepherd as sp

BIN = Path(sys.executable).parent
SHELL = BIN / "shepherd"
CORE = BIN / "vcs-core"
EXIT = 78
MISSING = '[bindings.missing]\ntype = "absent_test_driver"\n'
CORRECTED = '[bindings.filesystem]\ntype = "filesystem"\nbackend = "copy"\n'
INTERRUPT_PUSH = """
import os
from vcs_core.cli import main
from vcs_core.testing import workspace_materialization_module as materialization

original = materialization.Staging.write
def stop(self, root, before, data, mode):
    original(self, root, before, data, mode)
    if before.path == "vcscore.toml":
        os._exit(78)
materialization.Staging.write = stop
main(["push"])
"""
INTERRUPT = """
import os, sys
from shepherd.cli import main
from vcs_core import _restore_protocol as protocol

phase, *args = sys.argv[1:]
name = {"intent": "_prepare", "staged": "rename_exclusive", "moved": "rename_exclusive",
        "granted": "render_restore", "published": "_finish"}[phase]
original = getattr(protocol, name)
def stop(*a, **kw):
    if phase == "moved":
        original(*a, **kw)
    os._exit(78)
setattr(protocol, name, stop)
main(args)
"""


def _command(*args: str | Path, cwd: Path, refuse: bool = False, stop: str = "", other: Path | None = None) -> str:
    env = dict(os.environ)
    if other:
        env["VCS_CORE_HOME"] = str(other)
    if stop == "configuration":
        assert args == (CORE, "push")
        command = [sys.executable, "-I", "-c", INTERRUPT_PUSH]
    elif stop:
        command = [sys.executable, "-I", "-c", INTERRUPT, stop, *args[1:]]
    else:
        command = list(args)
    result = subprocess.run(
        command, cwd=cwd, env=env, check=False, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL
    )
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output
    if refuse:
        assert result.returncode != 0, args
        return output
    assert result.returncode == (EXIT if stop else 0), (args, output)
    return result.stdout


def _active_index(project: Path) -> Path | None:
    # The probe itself can refresh the active file. Call only before taking a baseline.
    if not any((project / ".git").glob("sharedindex.*")):
        return None
    active = _command("git", "rev-parse", "--shared-index-path", cwd=project).strip()
    return project / active if active else None


def _snapshot(project: Path, active: Path | None = None) -> dict:
    return {
        str(p.relative_to(project)): (
            p.stat().st_ino,
            # Git refreshes only this timestamp when opening a split index.
            None if p == active else p.stat().st_mtime_ns,
            p.stat().st_mode,
            hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None,
        )
        for p in project.rglob("*")
    }


def _blocked_push(project: Path, name: str) -> None:
    for args in (("--dry-run",), (), ()):
        before = _snapshot(project)
        assert name in _command(CORE, "push", *args, cwd=project, refuse=True)
        assert _snapshot(project) == before


def _retirements(parent: Path, identifier: str, other: Path) -> None:
    """Preserve unrelated occupants and retry a terminal result during a later attempt."""
    restore = (SHELL, "workspace", "restore", identifier)
    inspect = (SHELL, "workspace", "info", identifier)
    receipts = {}

    def status() -> dict:
        return json.loads(_command(*inspect, "--json", cwd=parent))

    def retry(attempt: str) -> None:
        receipt = json.loads(_command(*restore, "--retire-attempt", attempt, "--json", cwd=parent))
        assert receipt == receipts[attempt]

    def retire(reason: str, attempt: str) -> None:
        before = status()
        assert before["restore"]["eligible_reason"] == reason
        assert before["retire"] in _command(*inspect, cwd=parent)
        args = shlex.split(before["retire"])
        assert args == ["shepherd", "workspace", "restore", identifier, "--retire-attempt", attempt]
        result = json.loads(_command(SHELL, *args[1:], "--json", cwd=parent))
        assert result["reason"] == reason
        assert result["disposition"] == "retired"
        assert result["workspace_id"] == identifier
        assert result["attempt_id"] == attempt
        receipts[attempt] = result
        retry(attempt)
        retry(attempt)
        after = status()
        for key in ("checkpoint", "pending_runs", "pending_commits"):
            assert before[key] == after[key]
        print(json.dumps({"case": "retired", **result}), flush=True)

    for phase, managed in (("intent", False), ("intent", True), ("staged", False), ("staged", True), ("moved", False)):
        dest = parent / f"{phase}-{managed}"
        _command(*restore, dest, cwd=parent, stop=phase)
        attempt = status()["attempt_id"]
        staging = parent / f".vcs-core-restore-{attempt}"
        if phase == "moved":
            unaccounted = parent / "unaccounted"
            dest.rename(unaccounted)
            before = _snapshot(unaccounted)
            assert "retire" not in status()
            _command(*restore, "--retire-attempt", attempt, cwd=parent, refuse=True)
            assert _snapshot(unaccounted) == before
            unaccounted.rename(staging)
        if phase != "intent":
            marker = staging / ".git/vcs-core/pending-restore"
            assert marker.read_text() == attempt
            if phase == "staged" and not managed:
                original = parent / "original-marker"
                marker.rename(original)
                for fault in ("missing", "copied"):
                    if fault == "copied":
                        shutil.copy2(original, marker)
                        assert marker.stat().st_ino != original.stat().st_ino
                    before = _snapshot(staging)
                    assert "retire" not in status()
                    assert "--retire-attempt" not in _command(*inspect, cwd=parent)
                    _command(*restore, "--retire-attempt", attempt, cwd=parent, refuse=True)
                    assert _snapshot(staging) == before
                    assert status()["attempt_id"] == attempt
                    print(json.dumps({"case": "marker", "fault": fault, "retirement": "refused"}), flush=True)
                original.replace(marker)
        dest.mkdir()
        (dest / "owner").write_text("unrelated")
        if managed:
            _command(SHELL, "init", "--backend", "copy", cwd=dest, other=other)
        before = _snapshot(dest)
        retire("unused", attempt)
        assert not staging.exists()
        assert _snapshot(dest) == before

    lost = parent / "lost"
    _command(*restore, lost, cwd=parent, stop="granted")
    pending = status()
    attempt = pending["attempt_id"]
    assert pending["restore"]["render_granted"]
    retry(next(iter(receipts)))
    assert status()["restore"] == pending["restore"]
    staging = parent / f".vcs-core-restore-{attempt}"
    lost.rename(staging)
    assert "retire" not in status()
    _command(*restore, "--retire-attempt", attempt, cwd=parent, refuse=True)
    parked = parent / "parked"
    staging.rename(parked)
    retire("lost", attempt)
    parked.rename(lost)
    before = _snapshot(lost)
    _command(*restore, lost, cwd=parent, refuse=True)
    assert _snapshot(lost) == before

    successor = parent / "restored"
    _command(*restore, successor, cwd=parent, stop="published")
    before = _snapshot(successor)
    published = json.loads(_command(*restore, successor, "--json", cwd=parent))
    assert published["disposition"] == "published"
    # Cleanup may remove a reservation marker. A terminal retry must not
    # re-render user data or spend an old proposal.
    assert _snapshot(successor)["note"] == before["note"]
    before = _snapshot(successor)
    retry(attempt)
    assert _snapshot(successor) == before


def _doctor(project: Path, *, pending: bool = False) -> None:
    report = json.loads(_command(SHELL, "doctor", "--json", cwd=project, refuse=pending))
    assert report["workflow"] == "portable-quickstart", report
    assert report["ok"] is (not pending), report
    workspace = next(item for item in report["checks"] if item["name"] == "workspace")
    assert workspace["ok"] is (not pending), workspace


def _preview(project: Path, expected: dict[str, str]) -> dict:
    active = _active_index(project)
    before = _snapshot(project, active)
    count = sum(action != "matching" for action in expected.values())
    report = json.loads(_command(CORE, "push", "--dry-run", "--json", cwd=project))
    assert not report["blocked"], report
    assert report["physical_writes"] == count, report
    assert {p["path"]: p["action"] for p in report["files"]} == expected, report
    for args in (("status",), ("push", "--dry-run")):
        text = _command(CORE, *args, cwd=project)
        assert f"Physical writes: {count}" in text, text
        for name, action in expected.items():
            assert f"{name!r}: {action}" in text, text
    assert _snapshot(project, active) == before
    return report


def _blocked(project: Path, *terms: str) -> None:
    active = _active_index(project)
    before = _snapshot(project, active)
    report = json.loads(_command(CORE, "push", "--dry-run", "--json", cwd=project, refuse=True))
    assert report["blocked"], report
    for text in (
        " ".join(report["blockers"]),
        _command(CORE, "status", cwd=project),
        _command(CORE, "push", "--dry-run", cwd=project, refuse=True),
        _command(CORE, "push", cwd=project, refuse=True),
    ):
        assert all(term in text for term in terms), text
    assert _snapshot(project, active) == before


def _receipts(store: Store, references: list[str]) -> list:
    return [read_retained_output_settlement(store, ref) for ref in references]


def _repair(project: Path, phase: str, references: list[str]) -> None:
    """Interrupt after writing the config and use only the reported repair command."""
    config = project / "vcscore.toml"
    last = project / "zzz"
    before = last.read_bytes()
    store = Store.open_existing(str(repository_path(project)))
    receipts = _receipts(store, references)
    baseline = read_checkpoint(store._repo)[0]
    _command(CORE, "push", cwd=project, stop="configuration")
    written = _snapshot(project)["vcscore.toml"]
    assert config.read_text() == (MISSING if phase == "initial" else CORRECTED)
    assert last.read_bytes() == before
    ledger = read_materialization_run(store.repo_path)
    assert ledger
    (unit,) = ledger.planned_unit_ids
    checkpoint = ledger.unit_state[unit]["checkpoint_oid"]
    assert checkpoint != baseline == read_checkpoint(store._repo)[0]
    partial = _snapshot(project)
    _doctor(project, pending=True)
    report = json.loads(_command(CORE, "push", "--dry-run", "--json", cwd=project, refuse=True))
    progress = report["recovery"]
    assert report["blocked"], report
    assert report["physical_writes"] == 1, report
    assert progress["run_id"] == ledger.run_id, report
    assert progress["verdict"] == "outstanding", report
    files = {p["path"]: p["action"] for p in report["files"]}
    assert files["vcscore.toml"] == "completed", files
    assert files["zzz"] == "replace", files
    args = shlex.split(progress["next_action"].split("`")[1])
    assert args == ["vcs-core", "recover-materialization", "--mode", "repair"]
    for text in (_command(CORE, "status", cwd=project), _command(CORE, "push", "--dry-run", cwd=project, refuse=True)):
        assert all(term in text for term in (ledger.run_id, "outstanding", " ".join(args), "vcscore.toml", "zzz")), text
    assert _snapshot(project) == partial
    if phase == "initial":
        # On the unborn branch a removed intent-to-add file can look
        # like a plain deletion. No retry may take ownership of that index.
        draft = project / "draft"
        draft.write_text("intent")
        _command("git", "add", "-N", "draft", cwd=project)
        draft.unlink()
        marked = _snapshot(project)
        refusal = _command(CORE, *args[1:], cwd=project, refuse=True)
        assert "intent-to-add" in refusal, refusal
        assert "draft" in refusal, refusal
        assert _snapshot(project) == marked
        _command("git", "rm", "-f", "--cached", "--", "draft", cwd=project)
    assert read_materialization_run(store.repo_path) == ledger
    assert read_checkpoint(store._repo)[0] == baseline
    assert _receipts(store, references) == receipts
    _command(CORE, *args[1:], cwd=project)
    assert last.read_text() == ("new" if phase == "initial" else "after restore")
    assert stat.S_IMODE(last.stat().st_mode) == 0o600
    assert read_checkpoint(store._repo)[0] == checkpoint
    assert read_materialization_run(store.repo_path) is None
    complete = _snapshot(project)
    assert complete["vcscore.toml"] == written
    assert "No materialization" in _command(CORE, *args[1:], cwd=project)
    assert "Physical writes: 0" in _command(CORE, "push", cwd=project)
    _preview(project, {})
    _doctor(project)
    assert _snapshot(project) == complete
    assert _receipts(store, references) == receipts
    assert read_checkpoint(store._repo)[0] == checkpoint
    print(
        json.dumps(
            {
                "case": "configuration-repair",
                "phase": phase,
                "verdict": progress["verdict"],
                "run": ledger.run_id,
                "checkpoint": checkpoint,
                "repeat_writes": 0,
                "receipts_unchanged": True,
            }
        ),
        flush=True,
    )


def _inspection(project: Path) -> None:
    """After a partial first commit, report new files individually and preserve both indexes."""

    def git(*args: str) -> None:
        _command("git", *args, cwd=project)

    # Leave a real inactive shared file alongside the later partial index.
    git("update-index", "--split-index")
    inactive = _active_index(project)
    assert inactive
    assert inactive.is_file()
    git("update-index", "--no-split-index")
    git("add", "a")
    git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "partial")
    os.utime(project / "a", (100, 100))
    report = _preview(project, {})
    assert report["git"]["tracked"] == ["a"], report
    assert "pkg/model.py" in report["git"]["untracked"], report
    git("update-index", "--split-index")
    active = _active_index(project)
    assert active
    assert active != inactive
    assert inactive.is_file()
    _preview(project, {})
    _command(sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.'); import pkg.model", cwd=project)
    (cache,) = (project / "pkg/__pycache__").glob("model.*.pyc")
    _blocked(project, str(cache.relative_to(project)))
    excludes = project / ".git/info/exclude"
    excludes.parent.mkdir(exist_ok=True)
    with excludes.open("a") as stream:
        stream.write("\n/pkg/__pycache__/*.pyc\n")
    note = cache.with_name("note")
    note.write_text("unreviewed")
    _blocked(project, str(note.relative_to(project)))
    note.unlink()
    _preview(project, {})
    draft = project / "draft"
    draft.write_text("intent")
    git("add", "-N", "draft")
    _blocked(project, "draft", "intent-to-add")
    draft.unlink()
    _blocked(project, "draft", "intent-to-add")
    git("rm", "-f", "--cached", "--", "draft")
    _preview(project, {})
    git("update-index", "--no-split-index")
    print(
        json.dumps(
            {
                "case": "checkout-inspection",
                "import": "refused",
                "partial_commit": "clean",
                "inactive_mtime": "unchanged",
                "intent": "refused",
                "mode_drift": "refused",
                "index": "unchanged",
            }
        ),
        flush=True,
    )


def _binding_obligation(parent: Path) -> None:
    """Use a real internal buffered operation to prove file-only admission fails closed."""
    from vcs_core import VcsCore, build_builtin_substrate_context
    from vcs_core.sqlite_substrate import SQLiteSubstrate
    from vcs_core.substrates import MarkerSubstrate

    project = parent / "binding"
    project.mkdir()
    path = project / "file"
    path.write_text("first")
    _command(SHELL, "init", "--backend", "copy", cwd=project)
    with sp.open(project, backend="copy") as ws:
        ws.edit("file", "second").select()
        assert ws.read_text("file") == "second"
    store = Store.open_existing(str(repository_path(project)))
    context = build_builtin_substrate_context(store, workspace=project)
    database = parent / "outside.db"
    sqlite = SQLiteSubstrate(context, db_path=database)
    with VcsCore(str(project), substrates=[MarkerSubstrate(context), sqlite], store=store) as core:
        task = core.fork(core.ground, "sqlite-pending")
        core.exec("sqlite", "execute", scope=task, sql="CREATE TABLE items (id INTEGER)")
        core.merge(task, core.ground)
    checkpoint = read_checkpoint(store._repo)[0]
    pending = [item.oid for item in store.walk_pending()]
    assert pending
    _blocked(project, "unavailable materializer", "builtin:sqlite")
    assert path.read_text() == "first"
    assert not database.exists()
    assert read_checkpoint(store._repo)[0] == checkpoint
    assert read_materialization_run(store.repo_path) is None
    assert [item.oid for item in store.walk_pending()] == pending
    info = json.loads(_command(SHELL, "workspace", "list", "--json", cwd=parent))
    (identifier,) = (row["workspace_id"] for row in info if Path(row["path"]) == project)
    shutil.rmtree(project)
    report = json.loads(_command(SHELL, "workspace", "info", identifier, "--json", cwd=parent))
    assert "file-only" in report["restore_blocker"]
    assert "workspace restore" not in report["next"]
    target = parent / "binding-restored"
    _command(SHELL, "workspace", "restore", identifier, target, cwd=parent, refuse=True)
    assert not target.exists()
    assert read_materialization_run(store.repo_path) is None
    assert [item.oid for item in store.walk_pending()] == pending
    print(json.dumps({"case": "binding-obligation", "result": "refused", "restore": "blocked"}), flush=True)


def _configuration_repair(parent: Path) -> None:
    """Recover from an unavailable binding, then correct a pinned selection after restoration."""
    original = parent / "config"
    (original / "pkg").mkdir(parents=True)
    (original / "pkg/model.py").write_text("value = 3\n")
    (original / "a").write_text("first")
    (original / "zzz").write_text("old")
    (original / "zzz").chmod(0o600)
    _command(SHELL, "init", "--backend", "copy", cwd=original)
    (original / "a").write_text("local")
    references = []
    with sp.open(original, backend="copy") as ws:
        identifier = ws.ref.id
        for path, value in (("a", sp.FROM_CHECKOUT), ("vcscore.toml", MISSING), ("zzz", "new")):
            proposal = ws.edit(path, value, repo=ws.git_repo())
            proposal.select()
            ref = proposal.output().settlement_ref
            assert ref
            references.append(ref)
        assert ws.read_text("vcscore.toml") == MISSING
    assert not (original / "vcscore.toml").exists()
    _preview(original, {"a": "matching", "vcscore.toml": "create", "zzz": "replace"})
    (original / "zzz").chmod(0o640)
    _blocked(original, "zzz", "0640")
    (original / "zzz").chmod(0o600)
    _repair(original, "initial", references)
    shutil.rmtree(original)
    restored = parent / "config-restored"
    _command(SHELL, "workspace", "restore", identifier, restored, cwd=parent)
    assert (restored / "vcscore.toml").read_text() == MISSING
    assert "absent_test_driver" in _command(CORE, "activate", cwd=restored, refuse=True)
    _doctor(restored)
    _inspection(restored)
    with sp.open(restored, backend="copy") as ws:
        assert ws.ref.id == identifier
        basis = ws.git_repo()
        assert ws.read_text("vcscore.toml", repo=basis) == MISSING
        for path, value in (("vcscore.toml", CORRECTED), ("zzz", "after restore")):
            proposal = ws.edit(path, value, repo=basis)
            proposal.select()
            ref = proposal.output().settlement_ref
            assert ref
            references.append(ref)
            basis = ws.git_repo()
        assert ws.read_text("vcscore.toml", repo=basis) == CORRECTED
    assert (restored / "vcscore.toml").read_text() == MISSING
    _preview(restored, {"vcscore.toml": "replace", "zzz": "replace"})
    _repair(restored, "restored", references)
    assert "Repository validated" in _command(CORE, "activate", cwd=restored)
    with sp.open(restored, backend="copy") as ws:
        assert ws.ref.id == identifier
        assert ws.read_text("zzz") == "after restore"


def _run(parent: Path, root: Path) -> None:
    old = parent / "before"
    old.mkdir()
    (old / "note").write_bytes(b"original")
    _command(SHELL, "init", "--backend", "copy", cwd=old)
    (old / "local").write_bytes(b"creation\r\n")
    with sp.open(old, backend="copy") as ws:
        identifier = ws.ref.id
        basis = ws.git_repo()
        pending = ws.edit("local", sp.FROM_CHECKOUT, repo=basis).run_ref
        caller = ws.edit("note", "chosen", repo=basis).run_ref
        (scratch,) = (Path(os.environ["TMPDIR"]) / "vcs-core-overlay").glob(identifier + "-*")
        storage = ws.mg.store.repo_path
        paths = {
            "checkout": old,
            "restore_parent": parent,
            "store": Path(storage),
            "cache": Path(os.environ["VCS_CORE_CACHE_HOME"]),
            "scratch": scratch,
        }
        devices = {k: {"path": str(p), "device": p.stat().st_dev} for k, p in paths.items()}
        if sys.platform == "linux":
            assert old.stat().st_dev != Path(storage).stat().st_dev
        print(
            json.dumps(
                {
                    "case": "checkout-devices",
                    "devices": devices,
                    "uid": os.getuid(),
                    "carrier": type(ws.mg._filesystem_overlay_substrate()._backend).__name__,
                }
            ),
            flush=True,
        )
    shutil.rmtree(old)
    existing = parent / "existing"
    existing.mkdir()
    for occupied in (old, existing):
        _command(SHELL, "workspace", "restore", identifier, occupied, cwd=parent, refuse=True)
    assert not old.exists()
    assert not list(existing.iterdir())
    _retirements(parent, identifier, root / "second-home")
    restored = parent / "restored"
    assert not (restored / "local").exists()
    with sp.open(restored, backend="copy") as ws:
        assert ws.ref.id == identifier
        assert ws.runs[pending].output_state == "unconsumed"
        ws.runs[caller].select()
        assert ws.runs[pending].apply().settlement.action == "applied"
    with sp.open(restored, backend="copy") as ws:
        assert ws.runs[pending].output_state == "applied"
        assert ws.read_text("local") == "creation\r\n"
    for name in ("drift", "local"):
        (restored / name).write_bytes(b"unrelated")
        _blocked_push(restored, name)
        (restored / name).unlink()
    _command(CORE, "push", cwd=restored)
    assert (restored / "local").read_bytes() == b"creation\r\n"
    assert (restored / "note").read_bytes() == b"chosen"
    assert "Materialized 0 operations" in _command(CORE, "push", cwd=restored)
    (restored / "note").write_text("captured")
    with sp.open(restored, backend="copy") as ws:
        ws.edit("note", sp.FROM_CHECKOUT).select()
        ws.edit("after", "next").select()
    (restored / "note").write_text("chosen")
    _blocked_push(restored, "note")
    assert not (restored / "after").exists()
    (restored / "note").write_text("captured")
    _command(CORE, "push", cwd=restored)
    assert (restored / "after").read_text() == "next"
    assert "Materialized 0 operations" in _command(CORE, "push", cwd=restored)
    print(
        json.dumps(
            {
                "workspace": identifier,
                "local_creation": pending,
                "drift": "refused",
                "occupied": "refused",
                "reversion": "refused",
                "successor": "pushed",
            }
        )
    )


def main() -> None:
    """Run outside the checkout with independent client and project roots."""
    if not sys.flags.isolated or not __debug__ or sys.prefix == sys.base_prefix:
        raise SystemExit("Use an installed virtual environment with python -I and assertions enabled")
    for module in (sp, vcs_core):
        assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    start = time.monotonic()
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="control-"))).resolve()
        device = "/dev/shm" if sys.platform == "linux" else None
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="checkout-", dir=device))).resolve()
        for key in ("HOME", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "TMPDIR"):
            path = root / key.lower()
            path.mkdir(mode=0o700)
            os.environ[key] = str(path)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        tempfile.tempdir = None
        _run(parent, root)
        _configuration_repair(parent)
        _binding_obligation(parent)
    print(json.dumps({"case": "checkout-controls", "seconds": round(time.monotonic() - start, 3)}))


if __name__ == "__main__":
    main()
