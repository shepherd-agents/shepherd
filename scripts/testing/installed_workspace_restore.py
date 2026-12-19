"""Exercise same-host checkout loss and both pending edit origins through an installed client.

Run the client Python with -I. The script creates its own project and data home,
removes only that generated project, and never launches a worker or model.
"""

# ruff: noqa: INP001,T201
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve()
BIN = Path(sys.executable).parent
BASE = {
    "note.txt": (b"original", 0o600),
    "driver.py": (b"# original\r\n", 0o644),
    "asset.bin": (b"\x00\xff", 0o644),
    "tool": (b"#!/bin/sh\n", 0o700),
    "other": (b"#!/bin/sh\n", 0o755),
    ".gitignore": (b"*.bin\nscratch\n", 0o644),
}
SELECTED = {**BASE, "note.txt": (b"selected", 0o600), "driver.py": (b"# reviewed\r\n", 0o644)}
DECIDED = {**SELECTED, "note.txt": (b"pending", 0o600), "driver.py": (b"# pending\r\n", 0o644)}


def _client(step: str, facts: dict, backend: str) -> dict:
    """Each phase runs in a fresh interpreter, with no fixture state in the checkout."""
    import shepherd as sp

    with sp.open(".", backend="copy" if backend == "copy" else None) as ws:
        assert ws.workspace_path == Path.cwd()
        if step == "first":
            legacy = {"schema": "shepherd.workspace_control.workspace_ref.v1", "id": str(Path.cwd())}
            try:
                sp.WorkspaceRef.from_payload(legacy)
            except ValueError:
                pass
            else:
                raise AssertionError("Old path identity unexpectedly accepted.")
            first = ws.edit("note.txt", "pushed")
            first.select()
            # Checkpoint the reviewed driver before taking another local
            # capture on that path. A conflicting unpushed edit must refuse.
            captured = ws.edit("driver.py", sp.FROM_CHECKOUT)
            captured.select()
            return {
                "identity": ws.ref.to_payload(),
                "first": first.run_ref,
                "captured": captured.run_ref,
                "carrier": type(ws.mg._filesystem_overlay_substrate()._backend).__name__,
            }

        assert ws.ref == sp.WorkspaceRef.from_payload(facts["identity"])
        if step == "selected":
            chosen = ws.edit("note.txt", "selected")
            chosen.select()
            return {**facts, "chosen": chosen.run_ref}
        if step == "pending":
            base = ws.git_repo()
            caller = ws.edit("note.txt", "pending", repo=base)
            local = ws.edit("driver.py", sp.FROM_CHECKOUT, repo=base)
            assert caller.output_state == local.output_state == "unconsumed"
            return {**facts, "caller": caller.run_ref, "local": local.run_ref}

        caller = ws.runs[facts["caller"]]
        local = ws.runs[sp.RunRef(id=facts["local"])]
        assert caller.read_text("driver.py") == "# reviewed\r\n"
        assert local.read_text("note.txt") == "selected"
        assert local.read_text("driver.py") == "# pending\r\n"
        assert caller.read_text("note.txt") == "pending"
        for name in ("first", "chosen", "captured", "caller", "local"):
            run = ws.runs[facts[name]]
            assert run.status == "retained"
            assert run.trace().run_ref == facts[name]
            if name in ("first", "chosen", "captured"):
                assert run.output_state == "selected"
        if step == "decide":
            assert ws.read_text("note.txt") == "selected"
            assert ws.read_text("driver.py") == "# reviewed\r\n"
            assert caller.output_state == local.output_state == "unconsumed"
            assert caller.select().settlement.action == "selected"
            assert local.apply().settlement.action == "applied"
            return facts

        assert caller.output_state == "selected"
        assert local.output_state == "applied"
        assert ws.read_text("note.txt") == "pending"
        assert ws.read_text("driver.py") == "# pending\r\n"
        if step == "continue":
            from shepherd_dialect.workspace_control import WorkspaceControlError

            for decide in (caller.output().discard, local.release):
                try:
                    decide()
                except WorkspaceControlError as exc:
                    if "unconsumed" not in str(exc):
                        raise
                else:
                    raise AssertionError("duplicate settlement")
            successor = ws.edit("later.txt", "continued")
            successor.select()
            return {**facts, "successor": successor.run_ref}
        assert step == "restart"
        return facts


def _command(cwd: Path, *args: str) -> str:
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=180, check=False)
    assert result.returncode == 0, (args[:4], result.stdout, result.stderr)
    return result.stdout


def _inventory(project: Path, expected: dict[str, tuple[bytes, int]]) -> dict[str, tuple[int, int]]:
    assert {entry.name for entry in project.iterdir()} == {*expected, ".git"}
    observed = {}
    for name, (data, mode) in expected.items():
        path = project / name
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode), name
        assert info.st_nlink == 1, name
        assert path.read_bytes() == data, name
        assert stat.S_IMODE(info.st_mode) == mode, (name, oct(info.st_mode))
        observed[name] = (info.st_ino, info.st_mtime_ns)
    return observed


def _case(root: Path, backend: str) -> dict:
    project = root / "original"
    restored = root / "restored"
    project.mkdir()
    shell = str(BIN / "shepherd")
    core = str(BIN / "vcs-core")

    def client(where: Path, step: str, facts: dict) -> dict:
        return json.loads(
            _command(
                where,
                sys.executable,
                "-I",
                str(SCRIPT),
                "--client",
                step,
                "--backend",
                backend,
                "--facts",
                json.dumps(facts),
            )
        )

    def management(*args: str) -> dict | list:
        return json.loads(_command(root, shell, "workspace", *args, "--json"))

    _command(project, "git", "init", "--quiet", "--template=")
    for name, (data, mode) in BASE.items():
        (project / name).write_bytes(data)
        (project / name).chmod(mode)
    _command(project, "git", "add", "-f", *BASE)
    _command(
        project,
        "git",
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "baseline",
    )
    (project / "scratch").write_text("ignored")
    init = _command(project, shell, "init", "--backend", backend)
    json.loads(_command(project, shell, "doctor", "--json"))
    _command(project, core, "status")
    (project / "driver.py").write_bytes(SELECTED["driver.py"][0])
    facts = client(project, "first", {})
    identifier = facts["identity"]["id"]
    assert identifier in init
    _command(project, core, "push")
    assert (project / "note.txt").read_bytes() == b"pushed"
    assert stat.S_IMODE((project / "note.txt").stat().st_mode) == 0o600
    facts = client(project, "selected", facts)
    (project / "driver.py").write_bytes(DECIDED["driver.py"][0])
    facts = client(project, "pending", facts)
    assert (project / "note.txt").read_bytes() == b"pushed"
    attached = management("info", identifier)
    assert attached["workspace_id"] == identifier
    assert attached["state"] == "attached"
    assert attached["attachment_id"]
    assert not (Path(attached["store_path"]) / "prepared-runtime").exists()
    (project / "driver.py").write_text("uncaptured")
    (project / "unsaved").write_text("uncaptured")
    shutil.rmtree(project)
    assert [(row["workspace_id"], row["state"]) for row in management("list")] == [(identifier, "detached")]
    detached = management("info", identifier)
    assert detached["state"] == "detached"
    assert detached["workspace_id"] == identifier
    assert set(detached["pending_runs"]) == {facts["caller"], facts["local"]}
    assert set(detached["runs"]) == {facts[k] for k in ("first", "chosen", "captured", "caller", "local")}
    assert not project.exists()
    occupied = root / "occupied"
    occupied.mkdir()
    for destination in (project, occupied):
        refused = subprocess.run(
            [shell, "workspace", "restore", identifier, str(destination)],
            cwd=root,
            timeout=90,
            check=False,
            capture_output=True,
            text=True,
        )
        assert refused.returncode != 0
        assert "Traceback" not in refused.stderr
        assert not project.exists()
        assert not list(occupied.iterdir())
    assert management("info", identifier)["attempt_id"] is None
    receipt = management("restore", identifier, str(restored))
    assert receipt["workspace_id"] == identifier
    assert receipt["attachment_id"]
    assert receipt["attachment_id"] != attached["attachment_id"]
    assert Path(receipt["path"]) == restored
    assert not project.exists()
    assert _command(restored, "git", "ls-files", "-z") == ""
    assert _command(restored, "git", "rev-list", "--all") == ""
    assert receipt["git"]["index_empty"]
    assert set(receipt["git"]["ignored"]) == {path for path in SELECTED if path.endswith(".bin")}
    assert json.loads(_command(restored, core, "push", "--dry-run", "--json"))["physical_writes"] == 0
    before = _inventory(restored, SELECTED)
    assert "blockers:" not in _command(restored, core, "status").lower()
    assert "Would materialize 0 operations" in _command(restored, core, "push", "--dry-run")
    client(restored, "decide", facts)
    client(restored, "restart", facts)
    assert _inventory(restored, SELECTED) == before
    _command(restored, core, "push")
    written = _inventory(restored, DECIDED)
    assert "Materialized 0 operations" in _command(restored, core, "push")
    assert _inventory(restored, DECIDED) == written
    facts = client(restored, "continue", facts)
    _command(restored, core, "push")
    assert (restored / "later.txt").read_bytes() == b"continued"
    # Fresh setup at the old spelling must never rebind the restored history.
    previous = management("info", identifier)
    project.mkdir()
    initialized = _command(project, shell, "init", "--backend", backend)
    by_id = {row["workspace_id"]: row["state"] for row in management("list")}
    assert by_id.pop(identifier) == "attached"
    (fresh,) = by_id
    assert fresh in initialized
    assert by_id[fresh] == "attached"
    successor = management("info", identifier)
    for field in ("checkpoint", "runs", "pending_runs", "attachment_id", "store_path"):
        assert previous[field] == successor[field]
    assert management("info", fresh)["store_path"] != attached["store_path"]
    return {**facts, "attachment_id": receipt["attachment_id"], "attempt_id": receipt["attempt_id"], "fresh": fresh}


def main() -> None:
    """Exercise a fresh isolated installation, delegating each Python action to a new process."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("copy", "auto"), default="auto")
    parser.add_argument("--client", choices=("first", "selected", "pending", "decide", "restart", "continue"))
    parser.add_argument("--facts", default="{}")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled for release evidence.")
    if args.client:
        print(json.dumps(_client(args.client, json.loads(args.facts), args.backend)))
        return
    with tempfile.TemporaryDirectory(prefix="restore-check-") as scratch:
        root = Path(scratch).resolve()
        for name, child in (
            ("HOME", "user"),
            ("VCS_CORE_HOME", "home"),
            ("VCS_CORE_CACHE_HOME", "cache"),
            ("TMPDIR", "tmp"),
        ):
            os.environ[name] = str(root / child)
            (root / child).mkdir(mode=0o700)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        print(json.dumps(_case(root, args.backend), sort_keys=True))


if __name__ == "__main__":
    main()
