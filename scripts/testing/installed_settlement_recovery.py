"""Assert interrupted selection and checkout on a generated project in an installed environment.

Use the installed Python with -I and the prepared runtime layer. This private test kills only its
own generated child processes. No input project, Git repository or provider credentials are needed.
"""

# ruff: noqa: INP001,T201
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pygit2
import vcs_core
from shepherd_dialect.workspace_control import RunStartError, WorkspaceControlError
from vcs_core import _retained_output_selection as selection
from vcs_core.cli import main as vcs_cli
from vcs_core.runtime_api import repository_path
from vcs_core.testing import (
    read_checkpoint,
    read_materialization_run,
    read_pending_authority_settlement,
    read_retained_output_settlement,
)

import shepherd as sp

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Never

    from vcs_core._authority import PendingAuthoritySettlement
    from vcs_core.vcscore import VcsCore

TASK = """from pathlib import Path
from shepherd import GitRepo

def write(repo: GitRepo, step: str) -> None:
    folder = Path("src/data")
    seed = folder / "keep.txt"
    if step == "file-to-directory":
        seed.unlink()
        seed.mkdir()
        (seed / "item").write_text("new")
    elif step == "directory-to-file":
        seed.unlink()
        folder.rmdir()
        folder.write_text("new")
    elif step == "replace":
        seed.write_text("keep")
    elif step == "prepare":
        for name in ("A", "B", "C"):
            (folder / (name + ".txt")).write_text(name)
    elif step == "continue":
        value = "".join((folder / (n + ".txt")).read_text() for n in ("A", "B", "C"))
        (folder / "Z.txt").write_text(value)
    else:
        (folder / "next.txt").write_text((folder / "Z.txt").read_text())
"""
BINDIR = Path(sys.executable).parent
FOLDER = Path("src/data")
SENTINEL = 79
SCRIPT = Path(__file__).resolve()


@contextmanager
def _opened(backend: str | None) -> Iterator[sp.ShepherdWorkspace]:
    # The init flag validates one opening only. Request the carrier on each
    # real task/selection process. Direct checkout has its own CLI defaults.
    with sp.open(".", backend="copy" if backend == "copy" else None) as ws:
        active = ws.mg._filesystem_overlay_substrate()._backend
        assert active is not None
        if backend == "copy":
            assert type(active).__name__ == "CopyCarrierBackend"
        yield ws


def _output(ws: sp.ShepherdWorkspace, run: str) -> sp.RunOutput:
    (out,) = ws.runs.outputs(run_ref=run)
    assert out.owner.run_id == run
    return out


def _stop(mode: str, run: str, backend: str = "") -> None:
    """Child process only. Select and push through the public entry points."""
    assert Path.cwd().name == "project"
    assert Path.cwd().parent.name.startswith("settlement-check-")
    assert (FOLDER / "keep.txt").read_text() == "keep"
    if mode in {"partial", "complete"}:
        original = os.replace
        expected = "A.txt" if mode == "partial" else "Z.txt"

        def replace(source: str | Path, target: str | Path, **options: int) -> None:
            original(source, target, **options)
            if Path(source).name.startswith(".vcscore-materializing-"):
                assert target == expected
                assert os.path.samestat(os.fstat(options["dst_dir_fd"]), FOLDER.stat())
                os._exit(SENTINEL)

        with patch.object(os, "replace", replace):
            vcs_cli(["push"], standalone_mode=False)
    else:
        with _opened(backend) as ws:
            out = _output(ws, run)
            if mode == "before":
                real = selection.begin_pending_authority_settlement

                def stop_after_pending(owner: VcsCore, pending: PendingAuthoritySettlement) -> Never:
                    real(owner, pending)
                    os._exit(SENTINEL)

                with patch.object(selection, "begin_pending_authority_settlement", stop_after_pending):
                    out.select()
            elif mode == "after":
                with patch.object(
                    selection, "write_retained_output_settlement", side_effect=lambda *_: os._exit(SENTINEL)
                ):
                    out.select()
    raise AssertionError(f"missed interruption at {mode}")


def _interrupt(mode: str, run: str = "", backend: str | None = None) -> None:
    call = "import runpy, sys; runpy.run_path(sys.argv[1])['_stop'](*sys.argv[2:])"
    result = subprocess.run(
        [sys.executable, "-I", "-c", call, SCRIPT, mode, run, backend or ""], check=False, timeout=180
    )
    assert result.returncode == SENTINEL, (mode, result.returncode)


def _cli(*args: str, refused: bool = False) -> str:
    executable = "git" if args[0] == "git" else BINDIR / args[0]
    result = subprocess.run([executable, *args[1:]], capture_output=True, text=True, timeout=180, check=False)
    output = result.stdout + result.stderr
    assert (result.returncode != 0) == refused, (args, output)
    assert "Traceback" not in output, (args, output)
    return output


def _files() -> dict[str, tuple[bytes, int, int]]:
    return {p.name: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in FOLDER.iterdir()}


def _replacements(backend: str | None) -> None:
    """Refuse type replacements at seal and admit a subsequent ordinary edit."""
    original = _files()
    for kind, path in (("file-to-directory", FOLDER / "keep.txt"), ("directory-to-file", FOLDER)):
        with _opened(backend) as ws:
            basis = ws.git_repo()
            before = set(ws.mg.store.scope_registry_entries())
            try:
                ws.run("writer", repo=basis, step=kind, placement="jail")
            except RunStartError as error:
                cause = error.__cause__
            else:
                raise AssertionError(f"Admitted {kind} replacement")
            assert isinstance(cause, vcs_core.UnsupportedOverlayEntryError)
            assert cause.kind == kind
            assert cause.path == str(path)
            record = ws.runs.show("@latest")
            assert record is not None
            assert record.status == "failed"
            assert record.error == {"type": "UnsupportedOverlayEntryError", "message": str(cause)}
            assert not record.outputs
            assert record.terminalization.world_disposition == "discarded"
            (child,) = set(ws.mg.store.scope_registry_entries()) - before
            assert child.status == "discarded"
            assert not ws.mg.store.ref_exists(child.ref)
            assert not ws.mg.recovery_inventory().items
            assert ws.git_repo().basis.head == basis.basis.head
            print(json.dumps({"replacement": kind, "run": record.run_ref, "disposition": child.status}))
        assert _files() == original
        assert str(cause) in _cli("shepherd", "run", "show", record.run_ref)
        machine = json.loads(_cli("shepherd", "run", "show", record.run_ref, "--json"))
        assert machine["error"] == record.error
        assert not machine["outputs"]
    with _opened(backend) as ws:
        replacement = ws.run("writer", repo=ws.git_repo(), step="replace", placement="jail")
        assert replacement.record.enforcement == "jail"
        assert replacement.changed_paths == ("src/data/keep.txt",)
        replacement.select()
    assert _files() == original
    assert "Physical writes: 1" in _cli("vcs-core", "push")
    assert (FOLDER / "keep.txt").read_text() == "keep"
    assert "Physical writes: 0" in _cli("vcs-core", "push")
    print(json.dumps({"replacement": "regular", "run": replacement.run_ref, "disposition": "selected"}))


def _selection(run: str, mode: str, before: str, backend: str | None) -> str:
    _interrupt(mode, run, backend)
    committed = mode == "after"
    with _opened(backend) as ws:
        core = ws.mg
        (transaction,) = core.list_authority_settlement_pending()
        pending = read_pending_authority_settlement(core.store.repo_path, transaction)
        assert pending.parent_world_before == before
        assert pending.selection_operation_id
        assert pending.decision_ids
        assert pending.outcome == "allowed"
        assert pending.phase == "pending_action"
        observed = core.world_oid(core.ground)
        assert (observed != before) == committed
        assert core.recover_authority_settlements() == (transaction,)
        assert core.recover_authority_settlements() == ()
        assert core.world_oid(core.ground) == observed
        out = _output(ws, run)
        assert out.read_text("src/data/A.txt") == "A"
        history = core.resolve_operation_history(transaction, scope=core.ground)
        (settlement,) = (
            commit.metadata
            for commit in history.commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        )
        assert settlement["authority_operation_id"] == pending.authority_operation_id
        assert settlement["selection_operation_id"] == pending.selection_operation_id
        assert settlement["candidate_digest"] == pending.candidate_digest
        assert settlement["decision_ids"] == list(pending.decision_ids)
        assert settlement["permission_plan_digest"] == pending.permission_plan_digest
        assert settlement["settlement"] == ("selected" if committed else "not_selected")
        if committed:
            assert out.state == "selected"
            assert out.settlement_ref
            receipt = read_retained_output_settlement(core.store, out.settlement_ref)
            assert receipt.authority_operation_id == pending.authority_operation_id
            assert receipt.authority_settlement_operation_id == transaction
            assert receipt.operation_id == pending.selection_operation_id
            assert receipt.parent_world_before == before
            assert receipt.parent_world_after == observed
            assert receipt.output_world_oid == out.output_world_oid
            assert receipt.candidate_head == ws.git_repo().basis.head
        else:
            assert out.state == "unconsumed"
            assert out.settlement_ref
            assert read_retained_output_settlement(core.store, out.settlement_ref, missing_ok=True) is None
        print(
            json.dumps(
                {
                    "selection_stop": mode,
                    "run": run,
                    "transaction": transaction,
                    "selection": pending.selection_operation_id,
                    "parent": before,
                    "result": observed,
                    "settlement": settlement["settlement"],
                }
            )
        )
    with _opened(backend) as ws:
        assert not ws.mg.recover_authority_settlements()
        assert ws.mg.world_oid(ws.mg.ground) == observed
        if committed:
            out = _output(ws, run)
            try:
                out.select()
            except WorkspaceControlError as exc:
                refusal = str(exc)
            else:
                raise AssertionError("repeated selection succeeded")
            assert "unconsumed" in refusal
            assert read_retained_output_settlement(ws.mg.store, out.settlement_ref) == receipt
            assert ws.mg.world_oid(ws.mg.ground) == observed
        assert ws.mg.resolve_operation_history(transaction, scope=ws.mg.ground) == history
    return observed


def _interrupted_preview(mode: str, *, verdict: str, extra: str | None = None) -> None:
    report = json.loads(_cli("vcs-core", "push", "--dry-run", "--json", refused=True))
    assert report["blocked"], report
    assert report["recovery"]["verdict"] == verdict, report
    assert report["physical_writes"] == (2 if mode == "partial" else 0), report
    completed = FOLDER / ("A.txt" if mode == "partial" else "Z.txt")
    actions = {entry["path"]: entry["action"] for entry in report["files"]}
    assert actions[str(completed)] == "completed", actions
    if mode == "partial":
        assert actions[str(FOLDER / "B.txt")] == "create", actions
        assert actions[str(FOLDER / "C.txt")] == "create", actions
    for output in (_cli("vcs-core", "status"), _cli("vcs-core", "push", "--dry-run", refused=True)):
        assert verdict in output, output
        assert str(completed) in output, output
        if extra is not None:
            assert extra in report["recovery"]["diagnostic"], report
            assert extra in output, output


def _checkout(mode: str, world: str) -> None:
    original = _files()
    extra = Path("unrelated.txt")
    parked_extra = Path.cwd().parent / "parked-extra"
    extra.write_bytes(b"unrelated")
    assert str(extra) in _cli("vcs-core", "push", "--dry-run", refused=True)
    extra.rename(parked_extra)
    _cli("vcs-core", "push", "--dry-run")
    assert _files() == original
    store = Path(repository_path(Path.cwd()))
    assert store.is_relative_to(Path(os.environ["VCS_CORE_HOME"]))
    assert not (Path.cwd() / ".vcscore").exists()
    repo = pygit2.Repository(str(store))
    baseline, _ = read_checkpoint(repo)
    _interrupt(mode)
    ledger = read_materialization_run(str(store))
    assert ledger
    (unit,) = ledger.planned_unit_ids
    frozen = ledger.unit_state[unit]
    assert frozen["baseline_checkpoint_oid"] == baseline
    checkpoint, target = read_checkpoint(repo, frozen["checkpoint_oid"])
    assert target["identity"]["world_oid"] == world
    partial = _files()
    assert partial.keys() - original.keys() == ({"A.txt"} if mode == "partial" else {"Z.txt"})
    parked_extra.rename(extra)
    _interrupted_preview(mode, verdict="blocked", extra=str(extra))
    recovery = "repair" if mode == "partial" else "verify"
    for _ in range(2):
        refusal = _cli("vcs-core", "recover-materialization", "--mode", recovery, refused=True)
        assert str(extra) in refusal, refusal
        assert extra.read_bytes() == b"unrelated"
        assert _files() == partial
        assert read_materialization_run(str(store)) == ledger
        assert read_checkpoint(repo)[0] == baseline
    extra.unlink()
    _interrupted_preview(mode, verdict="outstanding" if mode == "partial" else "satisfied")
    assert _files() == partial
    if mode == "partial":
        assert "incomplete" in _cli("vcs-core", "recover-materialization", "--mode", "verify", refused=True)
        assert "Force cannot safely abandon" in _cli(
            "vcs-core", "recover-materialization", "--mode", "force", refused=True
        )
        assert _files() == partial
        # A was created before durable progress was recorded. Removing it
        # afterwards must not give a retry permission to create it again.
        first = FOLDER / "A.txt"
        parked = Path.cwd().parent / "parked.txt"
        first.rename(parked)
        for _ in range(2):
            blocked = _cli("vcs-core", "recover-materialization", "--mode", "repair", refused=True)
            assert "A.txt" in blocked
            assert _files() == original
            assert read_materialization_run(str(store)) == ledger
            assert read_checkpoint(repo)[0] == baseline
        parked.rename(first)
        assert _files() == partial
        # An intent-to-add with no physical file still blocks the B/C writes.
        draft = FOLDER / "draft"
        draft.write_bytes(b"draft")
        _cli("git", "add", "-N", str(draft))
        draft.unlink()
        index = Path(".git/index")
        signature = index.read_bytes(), index.stat().st_mtime_ns
        for _ in range(2):
            blocked = _cli("vcs-core", "recover-materialization", "--mode", "repair", refused=True)
            assert "intent-to-add" in blocked
            assert str(draft) in blocked
            assert (index.read_bytes(), index.stat().st_mtime_ns) == signature
            assert _files() == partial
            assert read_materialization_run(str(store)) == ledger
            assert read_checkpoint(repo)[0] == baseline
        _cli("git", "rm", "-f", "--cached", "--", str(draft))
        drift = FOLDER / "C.txt"
        drift.write_bytes(b"external")
        changed = _files()
        refusal = _cli("vcs-core", "recover-materialization", "--mode", "repair", refused=True)
        assert str(drift) in refusal
        assert "preserve" in refusal.lower()
        assert _files() == changed
        assert read_materialization_run(str(store)) == ledger
        assert read_checkpoint(repo)[0] == baseline
        assert drift.read_bytes() == b"external"
        drift.unlink()
        _cli("vcs-core", "recover-materialization", "--mode", "repair")
        assert _files()["A.txt"] == partial["A.txt"]
        assert {p: v[0] for p, v in _files().items()} == {
            "A.txt": b"A",
            "B.txt": b"B",
            "C.txt": b"C",
            "keep.txt": b"keep",
        }
    else:
        _cli("vcs-core", "recover-materialization", "--mode", "verify")
        assert _files() == partial
    assert read_checkpoint(repo)[0] == checkpoint
    assert read_materialization_run(str(store)) is None
    complete = _files()
    assert "No materialization" in _cli("vcs-core", "recover-materialization")
    assert "Materialized 0 operations" in _cli("vcs-core", "push")
    assert _files() == complete
    print(
        json.dumps(
            {
                "checkout_stop": mode,
                "run": ledger.run_id,
                "baseline": baseline,
                "target": checkpoint,
                "selected_world": world,
                "repeat_operations": 0,
            }
        )
    )


def main() -> None:
    """Run in an isolated installed bundle with the default or copy backend."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=["copy"])
    args = parser.parse_args()
    if not __debug__ or not sys.flags.isolated or sys.prefix == sys.base_prefix:
        raise SystemExit("Use an installed virtual environment with python -I and assertions enabled.")
    if {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_INDEX_FILE",
        "VCS_CORE_NESTED_OPERATIONS",
    } & os.environ.keys():
        raise SystemExit("Unset Git path overrides and experimental flags before running.")
    for module in (sp, vcs_core):
        assert Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    print(json.dumps({"bundle": version("shepherd-ai"), "backend": args.backend or "default"}))
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="settlement-check-") as directory:
        root = Path(directory).resolve()
        os.environ["GIT_CEILING_DIRECTORIES"] = str(root)
        os.environ["VCS_CORE_HOME"] = str(root / "data")
        os.environ["VCS_CORE_CACHE_HOME"] = str(root / "cache")
        project = root / "project"
        (project / FOLDER).mkdir(parents=True)
        os.chdir(project)
        try:
            (FOLDER / "keep.txt").write_text("seed")
            _cli("shepherd", "init", *(["--backend", args.backend] if args.backend else []))
            with _opened(args.backend) as ws:
                print(json.dumps({"carrier": type(ws.mg._filesystem_overlay_substrate()._backend).__name__}))
                ws.tasks.register_source(task_id="writer", module="write_test", source_text=TASK, entrypoint="write")
            _replacements(args.backend)
            with _opened(args.backend) as ws:
                run = ws.run("writer", repo=ws.git_repo(), step="prepare", placement="jail")
                assert run.record.enforcement == "jail"
                assert run.changed_paths == ("src/data/A.txt", "src/data/B.txt", "src/data/C.txt")
                before = ws.mg.world_oid(ws.mg.ground)
            assert _selection(run.run_ref, "before", before, args.backend) == before
            selected = _selection(run.run_ref, "after", before, args.backend)
            assert _files().keys() == {"keep.txt"}
            _checkout("partial", selected)
            with _opened(args.backend) as ws:
                follow = ws.run("writer", repo=ws.git_repo(), step="continue", placement="jail")
                assert follow.record.enforcement == "jail"
                assert follow.read_text("src/data/Z.txt") == "ABC"
                latest = follow.select().parent_world_after
            _checkout("complete", latest)
            with _opened(args.backend) as ws:
                last = ws.run("writer", repo=ws.git_repo(), step="finish", placement="jail")
                assert last.record.enforcement == "jail"
                assert last.read_text("src/data/next.txt") == "ABC"
                last.discard()
                assert not (FOLDER / "next.txt").exists()
                print(json.dumps({"subsequent_run": last.run_ref, "state": last.output_state}))
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    main()
