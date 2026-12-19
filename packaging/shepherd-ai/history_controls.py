"""Installed retirement, detached trace maintenance and local recapture on a generated project."""

# ruff: noqa: INP001
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from shepherd_dialect.workspace_control import WorkspaceControlError
from shepherd_dialect.workspace_control.session import execution_core
from vcs_core import ActivationError

import shepherd as sp

BIN = Path(sys.executable).parent
CLI = BIN / "shepherd"
CORE = BIN / "vcs-core"

SPILL = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA synchronous=FULL")
db.execute("PRAGMA cache_size=2")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE meta SET value='never committed'")
db.executemany("INSERT INTO meta VALUES (?,zeroblob(8192))", [(str(i),) for i in range(30)])
os._exit(85)
"""

STOP = """
import os, sys
from shepherd.cli import main
from vcs_core import _restore_protocol as protocol
publish = protocol.publish_locator
def stop(*a, **kw):
    publish(*a, **kw)
    os._exit(78)
protocol.publish_locator = stop
main(sys.argv[1:])
"""


def command(cwd: Path, *argv: str | Path, expected: int = 0) -> str:
    """Run a non-interactive installed command with the required exit code."""
    result = subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=False, timeout=90, stdin=subprocess.DEVNULL
    )
    assert result.returncode == expected, (argv, result.stdout, result.stderr)
    assert "Traceback" not in result.stderr, result.stderr
    return result.stdout


def inventory(root: Path) -> dict:
    """Compare content, inodes and timestamps through each refusal."""
    return {
        str(p.relative_to(root)): (p.stat().st_ino, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in root.rglob("*")
        if p.is_file()
    }


def recapture(project: Path, identifier: str) -> str:
    """Play out the documented remedy for two successive edits to one file."""
    driver = project / "driver.py"
    driver.write_bytes(b"# v2\n")
    with sp.open(project, backend="copy") as ws:
        first = ws.edit("driver.py", sp.FROM_CHECKOUT)
        first.select()
        original = first.run_ref
    driver.write_bytes(b"# v3\n")
    before = inventory(project)
    with sp.open(project, backend="copy") as ws:
        try:
            ws.edit("driver.py", sp.FROM_CHECKOUT)
        except ValueError as error:
            if "driver.py" not in str(error) or "conflict" not in str(error):
                raise
        else:
            raise AssertionError("Unexpected second local capture before checkout")
    blocked = json.loads(command(project, CORE, "push", "--dry-run", "--json", expected=1))
    assert blocked["blocked"]
    assert "driver.py" in str(blocked["blockers"])
    assert before == inventory(project)
    saved = project.parent / "saved"
    shutil.copyfile(driver, saved)
    with sp.open(project, activate=False) as ws:
        assert ws.ref.id == identifier
        exact = ws.runs[original]
        assert exact.output_state == "selected"
        assert exact.read_text("driver.py") == "# v2\n"
        driver.write_bytes(exact.read_text("driver.py").encode())
    command(project, CORE, "push")
    assert driver.read_bytes() == b"# v2\n"
    shutil.copyfile(saved, driver)
    with sp.open(project, backend="copy") as ws:
        second = ws.edit("driver.py", sp.FROM_CHECKOUT, repo=ws.git_repo())
        second.select()
        successor = second.run_ref
        assert original != successor
    command(project, CORE, "push")
    assert "Materialized 0 operations" in command(project, CORE, "push")
    assert driver.read_bytes() == saved.read_bytes() == b"# v3\n"
    return successor


def exercise(root: Path) -> None:
    """Retire a lost checkout after locator publication and exercise its replacement."""
    old = root / "old"
    old.mkdir()
    (old / "driver.py").write_bytes(b"# v1\n")
    (old / "driver.py").chmod(0o600)
    command(old, CLI, "init", "--backend", "copy")
    (old / "driver.py").chmod(0o644)
    with sp.open(old, backend="copy") as ws:
        try:
            ws.edit("driver.py", sp.FROM_CHECKOUT)
        except ValueError as exc:
            if "0644" not in str(exc) or "0600" not in str(exc):
                raise
        else:
            raise AssertionError("An equal-byte capture changed saved permissions")
        assert not ws.runs.list()
    (old / "driver.py").chmod(0o600)
    (old / "driver.py").write_bytes(b"# pending\n")
    with sp.open(old, backend="copy") as ws:
        identifier = ws.ref.id
        trace = ws.trace_store_path
        basis = ws.git_repo()
        pending = ws.edit("driver.py", sp.FROM_CHECKOUT, repo=basis).run_ref
        caller = ws.edit("other", "disjoint", repo=basis).run_ref
    stale, _ = execution_core(old, "copy")
    shutil.rmtree(old)

    def info() -> dict:
        return json.loads(command(root, CLI, "workspace", "info", identifier, "--json"))

    command(root, sys.executable, "-I", "-c", SPILL, trace, expected=85)
    before = inventory(trace.parent)
    report = info()
    assert "rollback" in report["diagnostic"]
    assert "--trace" in report["next"]
    assert before == inventory(trace.parent)
    for _ in range(2):
        result = json.loads(command(root, CLI, "run", "repair", "--workspace", identifier, "--trace", "--json"))
        assert sorted(result["pending_runs"]) == sorted((pending, caller))

    restore = ("workspace", "restore", identifier)
    lost = root / "lost"
    command(root, sys.executable, "-I", "-c", STOP, *restore, lost, expected=78)
    attempt = info()["attempt_id"]
    assert any((lost / ".git/vcs-core/projects").iterdir())
    parked = root / "parked"
    lost.rename(parked)
    assert info()["restore"]["eligible_reason"] == "lost"
    retry = (CLI, *restore, "--retire-attempt", attempt, "--json")
    retired = json.loads(command(root, *retry))
    assert retired["attempt_id"] == attempt
    assert retired["reason"] == "lost"
    assert "preserved history and project files" in retired["preserved"]
    assert identifier in retired["next"]
    parked.rename(lost)
    current = root / "current"
    restored = json.loads(command(root, CLI, *restore, current, "--json"))
    assert restored["attachment_id"] != retired["attachment_id"]
    for _ in range(2):
        before = inventory(lost)
        try:
            sp.open(lost, backend="copy")
        except RuntimeError:
            pass
        else:
            raise AssertionError("Retired locator accepted")
        assert inventory(lost) == before
        (lost / ".git/vcs-core/pending-restore").unlink(missing_ok=True)
    try:
        stale.activate()
    except ActivationError as error:
        if "detached or has moved" not in str(error):
            raise
    else:
        raise AssertionError("Old writer unexpectedly activated")

    with sp.open(current, backend="copy") as ws:
        assert ws.ref.id == identifier
        for run in (pending, caller):
            assert ws.runs[run].trace().run_ref == run
            assert ws.runs[run].output_state == "unconsumed"
        ws.runs[pending].select()
        ws.runs[caller].apply()
        refused = json.loads(command(current, CORE, "push", "--dry-run", "--json", expected=1))
        assert refused["blocked"]
        assert "session is active" in str(refused["blockers"])
        assert info()["pending_runs"] == []
    before = info()
    files = inventory(current)
    for _ in range(2):
        assert json.loads(command(root, *retry)) == retired
    after = info()
    assert files == inventory(current)
    for key in ("checkpoint", "pending_runs", "pending_commits", "attachment_id"):
        assert before[key] == after[key], key
    with sp.open(current, backend="copy") as ws:
        for run, state in ((pending, "selected"), (caller, "applied")):
            assert ws.runs[run].output_state == state
            try:
                ws.runs[run].discard()
            except WorkspaceControlError as error:
                if "unconsumed" not in str(error):
                    raise
            else:
                raise AssertionError("Repeated decision accepted")
    command(current, CORE, "push")
    assert (current / "driver.py").read_bytes() == b"# pending\n"
    assert (current / "driver.py").stat().st_mode & 0o777 == 0o600
    assert (current / "other").read_bytes() == b"disjoint"
    successor = recapture(current, identifier)
    print(
        json.dumps(
            {
                "case": "history",
                "workspace": identifier,
                "attempt": attempt,
                "attachment": restored["attachment_id"],
                "selected": pending,
                "applied": caller,
                "successor": successor,
                "trace": "repaired",
                "locator": "refused",
                "retry": "unchanged",
                "recapture": "resolved",
            }
        )
    )


if __name__ == "__main__":
    if not sys.flags.isolated or not __debug__:
        raise SystemExit("Use python -I with assertions enabled")
    with tempfile.TemporaryDirectory(prefix="history-") as name:
        area = Path(name).resolve()
        for key in ("HOME", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "TMPDIR"):
            child = area / key.lower()
            child.mkdir(mode=0o700)
            os.environ[key] = str(child)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        tempfile.tempdir = None
        exercise(area)
