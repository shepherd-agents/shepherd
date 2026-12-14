"""Run two sibling proposals and continue from their merged bytes before checkout.

Use a prepared virtual environment. This example owns a temporary project and
never runs a provider. Its second and third phases use new Python interpreters.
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


def propose(ws: sp.ShepherdWorkspace, label: str) -> sp.RunOutput:
    """Inspect exactly one retained proposal."""
    name = "A" if label == "other" else label
    expected = {"C": "AB", "Z": "ABAB"}.get(label, label)
    path = f"src/data/{name}.txt"
    repo = ws.git_repo()
    if name in {"C", "Z"}:
        run = ws.run("review", repo=repo, name=name, placement="jail")
    else:
        run = ws.run("write", repo=repo, name=f"{name}.txt", text=label, placement="jail")
    assert run.record.enforcement == "jail"
    assert ws.runs.trace(run.run_ref) is not None
    assert run.changeset().changed_paths == (path,)
    out = run.output()
    assert out.read_text(path) == expected
    print(
        json.dumps(
            {
                "label": label,
                "pid": os.getpid(),
                "run": run.run_ref,
                "output": out.output_id,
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
    return out


def siblings(ws: sp.ShepherdWorkspace) -> dict[str, str]:
    """Propose all siblings before making the first decision."""
    for task, source in (("write", SOURCE), ("review", REVIEW)):
        ws.tasks.register_source(task_id=task, module=f"example_{task}", source_text=source, entrypoint=task)
    before = checkout()
    basis = ws.git_repo().basis.head
    outputs = {}
    for label in ("A", "B", "other", "D"):
        assert ws.git_repo().basis.head == basis
        outputs[label] = propose(ws, label)
    assert checkout() == before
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
    assert outputs["other"].refresh().state == "unconsumed"
    outputs["other"].release()
    outputs["D"].discard()
    assert ws.git_repo().basis.head == merged
    propose(ws, "C").discard()
    assert checkout() == before
    return {key: out.owner.run_id for key, out in outputs.items()} | {"merged": merged}


def reopen(ws: sp.ShepherdWorkspace, records: dict[str, str]) -> None:
    """Check all four decisions after restart before accepting C."""
    assert ws.git_repo().basis.head == records["merged"]
    for name, action in (("A", "selected"), ("B", "applied"), ("other", "released"), ("D", "discarded")):
        (out,) = ws.runs.outputs(run_ref=records[name])
        assert out.state == action
        assert out.read_text(out.changed_paths[0]) == name
        assert out.settlement_evidence().settlement_action == action
        print(json.dumps({"run": records[name], "action": action, "receipt": out.settlement_ref}))
        try:
            out.select()
        except WorkspaceControlError as exc:
            assert "unconsumed" in str(exc)
        else:
            raise AssertionError("Settled output was reusable")
    propose(ws, "C").select()


def main() -> None:
    """Use isolated interpreters and explicit checkout commands."""
    if not __debug__:
        raise SystemExit("Run with assertions enabled.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("copy", "clonefile", "kernel", "fuse"))
    args = parser.parse_args()
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix="shepherd-continue-") as tmp:
        project = Path(tmp).resolve()
        (project / "src/data").mkdir(parents=True)
        (project / "src/data/keep.txt").write_text("original")
        os.environ["GIT_CEILING_DIRECTORIES"] = str(project)
        subprocess.run([BIN / "shepherd", "init"], cwd=project, check=True)
        previous = Path.cwd()
        os.chdir(project)
        try:
            before = checkout()
            with sp.open(".", backend=args.backend) as ws:
                records = siblings(ws)
            for phase in ("reopen", "verify"):
                call = (
                    "import json,runpy,sys,shepherd as sp\n"
                    "records, backend = json.loads(sys.argv[2])\n"
                    "with sp.open('.',backend=backend) as ws:\n"
                    "    fn = runpy.run_path(sys.argv[1])\n"
                    + (
                        "    fn['reopen'](ws,records)"
                        if phase == "reopen"
                        else "    fn['propose'](ws, 'Z').discard()"
                    )
                )
                subprocess.run(
                    [sys.executable, "-I", "-c", call, script, json.dumps([records, args.backend])], check=True
                )
                if phase == "reopen":
                    assert checkout() == before
                    subprocess.run([BIN / "vcs-core", "push", "--dry-run"], check=True)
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
