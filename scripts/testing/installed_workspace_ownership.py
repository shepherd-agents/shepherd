"""Subprocess controls for managed checkout exclusion and daemon handoff.

Run with an isolated client interpreter. Barriers intercept a specific operation
but delegate the original command, setup, ownership and publication to production.
No process, project, Git repository or data home predates the fixture.
"""

# ruff: noqa: INP001,T201
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

SCRIPT = Path(__file__).resolve()
BINDIR = Path(sys.executable).parent
CORE = BINDIR / "vcs-core"
SP = BINDIR / "shepherd"
INIT = (SP, "init", "--backend", "copy")
CHILD = (sys.executable, "-I", str(SCRIPT), "--child")
STOP = 74


def _env(root: Path) -> dict[str, str]:
    root.mkdir()
    result = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    for key in ("HOME", "TMPDIR", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "XDG_RUNTIME_DIR"):
        value = root / key.lower()
        value.mkdir(mode=0o700)
        result[key] = str(value)
    return result


def _run(directory: Path, env: dict, *argv: str | Path, refuse: str = "") -> str:
    result = subprocess.run(argv, cwd=directory, env=env, check=False, capture_output=True, text=True, timeout=90)
    output = result.stdout + result.stderr
    if refuse:
        assert result.returncode != 0, (argv, output)
        assert refuse.lower() in output.lower(), (argv, output)
    else:
        assert result.returncode == 0, (argv, output)
    return result.stdout


def _wait(path: Path, process: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + 90
    while not path.exists():
        if process and process.poll() is not None:
            raise AssertionError((process.returncode, process.communicate()))
        if time.monotonic() >= deadline:
            raise AssertionError(f"did not reach barrier {path}")
        time.sleep(0.05)


def _child(action: str, *args: str) -> None:
    if action in {"select", "capture"}:
        import shepherd as sp

        with sp.open(".", backend="copy") as ws:
            if action == "select":
                ws.edit(args[0], args[1]).select()
            else:
                ws.edit(args[0], sp.FROM_CHECKOUT)
        return
    if action == "inspect-daemon":
        from vcs_core._cli_ipc import live_session_info, send_session_request
        from vcs_core._posix_primitives import process_identity

        info = live_session_info()
        assert info is not None
        assert info.daemon_instance_id
        assert process_identity(info.pid).started == info.process_start
        reply = send_session_request(info, "get_state")
        assert reply["ok"]
        assert reply["result"]["daemon_instance_id"] == info.daemon_instance_id
        assert "psutil" not in sys.modules
        return

    barrier, program, *argv = args
    root = Path(barrier)

    def pause() -> None:
        (root / "blocked").touch()
        _wait(root / "proceed")

    if action == "init":
        from vcs_core import _project_storage as project

        run = project.subprocess.run

        def before_git(command: list[str], *args: object, **kwargs: object) -> object:
            if command[:2] == ["git", "init"]:
                pause()
            return run(command, *args, **kwargs)

        project.subprocess.run = before_git
    elif action in {"restore-before", "restore-after"}:
        from vcs_core import _restore_protocol as restore

        arrive = restore.rename_exclusive

        def at_move(*args: object, **kwargs: object) -> None:
            if action == "restore-after":
                arrive(*args, **kwargs)
            pause()
            os._exit(STOP)

        restore.rename_exclusive = at_move
    elif action in {"push", "interrupt", "repair"}:
        from vcs_core import materialization

        apply = materialization.apply_workspace

        def at_write(*args: object, **kwargs: object) -> object:
            pause()
            if action == "interrupt":
                os._exit(STOP)
            result = apply(*args, **kwargs)
            if action == "repair":
                os._exit(STOP)
            return result

        materialization.apply_workspace = at_write
    else:
        raise ValueError(action)

    sys.argv = [program, *argv]
    if program == str(CORE):
        from vcs_core.cli import main
    else:
        from shepherd.cli import main
    main()


@contextlib.contextmanager
def _blocked(directory: Path, env: dict, action: str, *argv: str | Path) -> Iterator[None]:
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as temp:
        root = Path(temp)
        with subprocess.Popen(
            [*CHILD, action, root, *argv],
            cwd=directory,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as holder:
            try:
                _wait(root / "blocked", holder)
                yield
            finally:
                (root / "proceed").touch()
                try:
                    output, _ = holder.communicate(timeout=90)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    raise
            expected = 0 if action in {"init", "push"} else STOP
            assert holder.returncode == expected, (holder.returncode, output)


def _writers(root: Path, first: dict, second: dict, *, repair: bool) -> None:
    project = root / "original"
    nested = project / "sub"
    nested.mkdir(parents=True)
    target = nested / "doc"
    target.write_text("old")
    _run(project, first, "git", "init", "--quiet", "--template=")
    _run(project, first, "git", "add", "sub/doc")
    _run(
        project,
        first,
        "git",
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--quiet",
        "-m",
        "original",
    )
    linked = root / "linked"
    _run(project, first, "git", "worktree", "add", "--quiet", "--detach", linked)
    for directory, client, path, value in (
        (project, first, "sub/doc", "first"),
        (nested, second, "doc", "second"),
        (linked, second, "sub/doc", "linked"),
    ):
        _run(directory, client, *INIT)
        _run(directory, client, *CHILD, "select", path, value)
        preview = _run(directory, client, CORE, "push", "--dry-run")
        assert "Would materialize" in preview, preview
        assert "0 operations" not in preview, preview
    if repair:
        with _blocked(project, first, "interrupt", CORE, "push"):
            assert target.read_text() == "old"
        action = "repair"
        argv = (CORE, "recover-materialization")
    else:
        action = "push"
        argv = (CORE, "push")
    with _blocked(project, first, action, *argv):
        _run(nested, second, CORE, "push", refuse="busy")
        _run(nested, second, *CHILD, "capture", "doc", refuse="busy")
        assert target.read_text() == "old"
        _run(linked, second, CORE, "push")
        assert (linked / "sub/doc").read_text() == "linked"
    assert target.read_text() == "first"
    _run(nested, second, CORE, "push", refuse="doc")
    assert target.read_text() == "first"
    if repair:
        target.write_text("later edit")
        for _ in range(2):
            _run(project, first, CORE, "recover-materialization", refuse="doc")
            assert target.read_text() == "later edit"
        target.write_text("first")
        _run(project, first, CORE, "recover-materialization")
    assert "Materialized 0 operations" in _run(project, first, CORE, "push")


def _setup_and_restore(root: Path, first: dict, second: dict) -> None:
    project = root / "project"
    (project / "sub").mkdir(parents=True)
    (project / "sub/doc").write_text("saved")
    with _blocked(project, first, "init", *INIT):
        assert not (project / ".git").exists()
        _run(project / "sub", second, CORE, "init", refuse="busy")
        _run(project, second, *INIT, refuse="busy")
        assert not (project / ".git").exists()
    _run(project, second, CORE, "init", refuse="VCS_CORE_HOME")
    _run(project, second, *INIT, refuse="VCS_CORE_HOME")
    rows = json.loads(_run(root, first, SP, "workspace", "list", "--json"))
    assert len(rows) == 1
    identifier = rows[0]["workspace_id"]
    shutil.rmtree(project)
    parent = root / "parent"
    parent.mkdir()
    destination = parent / "Out"
    restore = (SP, "workspace", "restore", identifier, destination, "--json")
    with _blocked(root, first, "restore-before", *restore):
        assert not destination.exists()
        _run(parent, second, CORE, "init", refuse="busy")
    (staging,) = parent.glob(".vcs-core-restore-*")
    assert (staging / ".git/vcs-core/pending-restore").exists()
    _run(parent, second, CORE, "init", refuse="pending restore")
    _run(parent, second, *INIT, refuse="pending restore")
    assert not (parent / ".git").exists()
    assert not (parent / ".vcscore").exists()
    with _blocked(root, first, "restore-after", *restore):
        assert (destination / ".git/vcs-core/pending-restore").exists()
        _run(destination, second, CORE, "init", refuse="busy")
    nested = destination / "nested"
    nested.mkdir()
    for where in (destination, nested):
        _run(where, second, CORE, "init", refuse="restore")
        _run(where, second, *INIT, refuse="restore")
    nested.rmdir()
    receipt = json.loads(_run(root, first, *restore))
    assert receipt["workspace_id"] == identifier
    assert (destination / "sub/doc").read_text() == "saved"
    assert not (destination / ".git/vcs-core/pending-restore").exists()


def _daemon(root: Path, first: dict, second: dict) -> None:
    project = root / "project"
    project.mkdir()
    _run(project, first, *INIT)
    (row,) = json.loads(_run(root, first, SP, "workspace", "list", "--json"))
    identifier = row["workspace_id"]
    info = json.loads(_run(root, first, SP, "workspace", "info", identifier, "--json"))
    store = Path(info["store_path"])
    session = store / "session.json"
    lock = store / "session.lock"
    with subprocess.Popen(
        [CORE, "session", "start", "--foreground"],
        env=first,
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as daemon:
        try:
            _wait(session, daemon)
            metadata = json.loads(session.read_bytes())
            assert metadata["pid"] == daemon.pid
            assert Path(metadata["socket_path"]).parent.name == identifier
            assert lock.read_text().splitlines()[3] == metadata["process_start"]
            for zone in ("UTC", "Australia/Melbourne"):
                client = {**second, "VCS_CORE_HOME": first["VCS_CORE_HOME"], "TZ": zone}
                _run(project, client, *CHILD, "inspect-daemon")
                _run(project, client, CORE, "session", "status")
                _run(project, client, CORE, "session", "start", "--foreground", refuse="already running")
                _run(project, client, CORE, "push", refuse="session")
                _run(project, client, *CHILD, "select", "new", "text", refuse="session")
            _run(project, first, CORE, "session", "stop")
            output, _ = daemon.communicate(timeout=20)
            assert daemon.returncode == 0, output
        finally:
            if daemon.poll() is None:
                daemon.terminate()
    assert not lock.exists()
    assert not session.exists()
    assert not Path(metadata["socket_path"]).exists()
    _run(project, first, *CHILD, "select", "new", "saved")
    _run(project, first, CORE, "push")
    assert (project / "new").read_text() == "saved"


def main() -> None:
    """Run one or all ownership schedules in independent generated homes."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", choices=("daemon", "writers", "repair", "setup"))
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled for release evidence.")
    cases = ("daemon", "writers", "repair", "setup") if args.case is None else (args.case,)
    for name in cases:
        with tempfile.TemporaryDirectory(prefix="ownership-check-") as temp:
            root = Path(temp).resolve()
            first = _env(root / "first")
            second = _env(root / "second")
            if name == "daemon":
                _daemon(root, first, second)
            elif name == "setup":
                _setup_and_restore(root, first, second)
            else:
                _writers(root, first, first if name == "writers" else second, repair=name == "repair")
            print(
                json.dumps(
                    {
                        "case": name,
                        "result": "passed",
                        "psutil_installed": importlib.util.find_spec("psutil") is not None,
                    }
                )
            )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _child(*sys.argv[2:])
    else:
        main()
