"""Run two sibling proposals and continue from their merged bytes before checkout.

Run with ordinary Python and Git. Add --prepared to repeat the story with
confined Python tasks. This example owns a temporary project and never calls a model. Each review, settlement and continuation starts in a fresh Python interpreter.
"""

# ruff: noqa: INP001, PT017
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from shepherd_dialect.workspace_control import WorkspaceControlError

import shepherd as sp

BIN = Path(sys.executable).parent
SOURCE = """from pathlib import Path
from shepherd import GitRepo

def write(repo: GitRepo, name: str, text: str) -> None:
    (Path("src/data") / name).write_text(text)
"""
REVIEW = """from pathlib import Path
from shepherd import GitRepo

def review(repo: GitRepo, name: str) -> None:
    root = Path("src/data")
    assert (root / "keep.txt").read_text() == "original"
    assert not (root / "D.txt").exists()
    value = (root / "A.txt").read_text() + (root / "B.txt").read_text()
    if name == "Z":
        value = (root / "C.txt").read_text() + value
    (root / (name + ".txt")).write_text(value)
"""


def checkout() -> dict[str, str]:
    """Inspect the complete ordinary file inventory."""
    return {
        path.as_posix(): path.read_text()
        for path in Path().rglob("*")
        if path.parts[0] not in {".vcscore", ".git"} and path.is_file()
    }


def propose(ws: sp.ShepherdWorkspace, label: str, *, prepared: bool) -> sp.WorkspaceRun:
    """Inspect exactly one retained proposal."""
    name = "A" if label == "other" else label
    expected = {"C": "AB", "Z": "ABAB"}.get(label, label)
    path = f"src/data/{name}.txt"
    repo = ws.git_repo()
    if prepared:
        if name in {"C", "Z"}:
            run = ws.run("review", repo=repo, name=name, placement="jail")
        else:
            run = ws.run("write", repo=repo, name=f"{name}.txt", text=label, placement="jail")
        assert run.record.enforcement == "jail"
    else:
        # An external editor can take exactly these selected inputs and return text.
        # Keep the edit deterministic so the example works without an account.
        text = label
        if name in {"C", "Z"}:
            text = ws.read_text("src/data/A.txt", repo=repo) + ws.read_text("src/data/B.txt", repo=repo)
            if label == "Z":
                text = ws.read_text("src/data/C.txt", repo=repo) + text
        run = ws.edit(path, text, repo=repo)
        assert run.record.enforcement == "advisory"
    trace = run.trace()
    assert trace is not None
    if not prepared:
        descriptor = trace.events[0]["proposal"]
        assert descriptor["output_path"] == path
        assert descriptor["content"]["basis"]["head"] == repo.basis.head
        assert descriptor["content"]["byte_length"] == len(expected.encode())
        assert descriptor["content"]["changed"]
    assert run.changed_paths == run.changeset().changed_paths == (path,)
    assert run.read_text(path) == expected
    print(
        json.dumps(
            {
                "label": label,
                "pid": os.getpid(),
                "workspace_id": ws.ref.id,
                "workspace_path": str(ws.workspace_path),
                "run": run.run_ref,
                "output": run.output().output_id,
                "basis": repo.basis.head,
                "task": run.record.task_version,
                "enforcement": run.record.enforcement,
                "path": path,
                "value": expected,
                "grant": run.record.may_profile,
            }
        ),
        flush=True,
    )
    return run


def siblings(ws: sp.ShepherdWorkspace, *, prepared: bool) -> dict[str, str]:
    """Propose all siblings before making the first decision."""
    if prepared:
        for task, source in (("write", SOURCE), ("review", REVIEW)):
            ws.tasks.register_source(task_id=task, module=f"example_{task}", source_text=source, entrypoint=task)
    before = checkout()
    original = ws.git_repo()
    basis = original.basis.head
    outputs = {}
    for label in ("A", "B", "other", "D"):
        assert ws.git_repo().basis.head == basis
        outputs[label] = propose(ws, label, prepared=prepared)
    assert checkout() == before
    assert ws.git_repo().basis.head == basis
    return {key: run.run_ref for key, run in outputs.items()} | {"basis": basis, "workspace_id": ws.ref.id}


def decide(ws: sp.ShepherdWorkspace, records: dict[str, str], *, prepared: bool) -> None:
    """Resume all four pending proposals by their exact IDs before deciding any of them."""
    before = checkout()
    original = ws.git_repo()
    assert original.basis.head == records["basis"]
    outputs = {label: ws.runs[records[label]] for label in ("A", "B", "other", "D")}
    assert len({run.run_ref for run in outputs.values()}) == 4
    for label, run in outputs.items():
        path = f"src/data/{'A' if label == 'other' else label}.txt"
        assert run.output_state == "unconsumed"
        assert run.run_ref == records[label]
        assert run.changed_paths == run.changeset().changed_paths == (path,)
        assert run.read_text(path) == label
        assert run.trace().run_ref == records[label]
    print(json.dumps({"pid": os.getpid(), "pending": records}), flush=True)
    outputs["A"].select()
    result = outputs["B"].apply()
    assert result.authority_outcome == "allowed"
    assert result.settlement.applied_head != result.settlement.candidate_head
    merged = ws.git_repo().basis.head
    assert merged == result.settlement.applied_head
    try:
        outputs["other"].apply()
    except WorkspaceControlError as exc:
        assert "overlap" in str(exc)
        assert "A.txt" in str(exc)
    else:
        raise AssertionError("Conflicting path was accepted")
    assert ws.git_repo().basis.head == merged
    assert outputs["other"].output_state == "unconsumed"
    outputs["other"].release()
    outputs["D"].discard()
    assert ws.git_repo().basis.head == merged
    assert outputs["B"].output().read_file("src/data/A.txt") is None
    assert ws.read_text("src/data/A.txt") == "A"
    assert ws.read_text("src/data/B.txt") == "B"
    if not prepared:
        try:
            ws.edit("src/data/stale.txt", "refuse", repo=original)
        except (ValueError, WorkspaceControlError):
            pass
        else:
            raise AssertionError("Stale proposal was accepted")
    propose(ws, "C", prepared=prepared).discard()
    assert checkout() == before
    records["merged"] = merged


def reopen(ws: sp.ShepherdWorkspace, records: dict[str, str], *, prepared: bool) -> None:
    """Check all four decisions after restart before accepting C."""
    assert ws.ref.id == records["workspace_id"]
    assert ws.git_repo().basis.head == records["merged"]
    for name, action in (("A", "selected"), ("B", "applied"), ("other", "released"), ("D", "discarded")):
        run = ws.runs[records[name]]
        assert run.status == "retained"
        assert run.output_state == action
        assert run.read_text(run.changed_paths[0]) == name
        out = run.output()
        assert out.settlement_evidence().settlement_action == action
        print(json.dumps({"run": records[name], "action": action, "receipt": out.settlement_ref}))
        for select in (out.select, run.select):
            try:
                select()
            except WorkspaceControlError as exc:
                assert "unconsumed" in str(exc)
            else:
                raise AssertionError("Settled output was reusable")
    propose(ws, "C", prepared=prepared).select()


def review(phase: str, path: str, backend: str | None, *, prepared: bool) -> None:
    """Use the saved identities outside the working tree. Each phase has one open session."""
    handoff = Path(path)
    records = json.loads(handoff.read_text())
    with sp.open(".", backend=backend) as ws:
        assert ws.ref.id == records["workspace_id"]
        if phase == "decide":
            decide(ws, records, prepared=prepared)
            handoff.write_text(json.dumps(records))
        elif phase == "reopen":
            reopen(ws, records, prepared=prepared)
        else:
            assert phase == "verify"
            propose(ws, "Z", prepared=prepared).discard()


def preview() -> None:
    """Check both checkout previews without changing the project."""
    command = [BIN / "vcs-core", "push", "--dry-run"]
    text = subprocess.check_output(command, text=True)
    print(text, end="")
    report = json.loads(subprocess.check_output([*command, "--json"], text=True))
    expected = {f"src/data/{name}.txt": "create" for name in "ABC"}
    assert not report["blocked"]
    assert report["physical_writes"] == len(report["files"]) == len(expected)
    assert {item["path"]: item["action"] for item in report["files"]} == expected
    assert "Physical writes: 3" in text
    for path, action in expected.items():
        assert f"{path!r}: {action}" in text


def main() -> None:
    """Use isolated interpreters and explicit checkout commands."""
    if not __debug__:
        raise SystemExit("Run with assertions enabled.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared", action="store_true", help="Use the optional Python worker")
    parser.add_argument("--backend", choices=("copy", "clonefile", "kernel", "fuse"))
    args = parser.parse_args()
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix="shepherd-continue-") as tmp:
        project = Path(tmp).resolve() / "project"
        os.environ["VCS_CORE_HOME"] = str(project.parent / "data")
        if not args.prepared:
            os.environ["VCS_CORE_CACHE_HOME"] = str(project.parent / "cache")
        (project / "src/data").mkdir(parents=True)
        (project / "src/data/keep.txt").write_text("original")
        os.environ["GIT_CEILING_DIRECTORIES"] = str(project.parent)
        subprocess.run([BIN / "shepherd", "init"], cwd=project, check=True)
        previous = Path.cwd()
        os.chdir(project)
        try:
            before = checkout()
            with sp.open(".", backend=args.backend) as ws:
                records = siblings(ws, prepared=args.prepared)
            if not args.prepared:
                info = subprocess.check_output(
                    [BIN / "shepherd", "workspace", "info", records["workspace_id"], "--json"], text=True
                )
                assert json.loads(info)["sizes"]["prepared-runtime"] == 0
            handoff = project.parent / "pending.json"
            handoff.write_text(json.dumps(records))
            for phase in ("decide", "reopen", "verify"):
                call = (
                    "import json,runpy,sys\n"
                    "backend, prepared = json.loads(sys.argv[4])\n"
                    "runpy.run_path(sys.argv[1])['review'](sys.argv[2], sys.argv[3], backend, prepared=prepared)"
                )
                options = json.dumps([args.backend, args.prepared])
                subprocess.run([sys.executable, "-I", "-c", call, script, phase, handoff, options], check=True)
                if phase == "decide":
                    assert checkout() == before
                if phase == "reopen":
                    assert checkout() == before
                    preview()
                    assert checkout() == before
                    subprocess.run([BIN / "vcs-core", "push"], check=True)
                    after = before | {"src/data/A.txt": "A", "src/data/B.txt": "B", "src/data/C.txt": "AB"}
                    assert checkout() == after
                    repeat = subprocess.check_output([BIN / "vcs-core", "push"], text=True)
                    assert "Materialized 0 operations." in repeat
            assert checkout() == after
        finally:
            os.chdir(previous)


if __name__ == "__main__":
    main()
