"""Subprocess controls for checkout exclusion, daemon handoff, cache and disposal.

Run with an isolated client interpreter. Barriers intercept a specific operation
but delegate the original command, setup, ownership and publication to production.
No process, project, Git repository or data home predates the fixture.
"""

# ruff: noqa: INP001,T201
from __future__ import annotations

import argparse
import contextlib
import fcntl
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
CASES = ("daemon", "writers", "repair", "setup", "disposal", "cache", "disposal-retry")
DELETE = (SP, "workspace", "delete")
ASSET_SIZE = 3 * 1024 * 1024


def _env(root: Path) -> dict[str, str]:
    root.mkdir()
    result = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    for key in ("HOME", "TMPDIR", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "XDG_RUNTIME_DIR"):
        value = root / key.lower()
        value.mkdir(mode=0o700)
        result[key] = str(value)
    return result


def _run(directory: Path, env: dict, *argv: str | Path, refuse: str = "", answer: str = "") -> str:
    result = subprocess.run(
        argv, cwd=directory, env=env, check=False, input=answer, capture_output=True, text=True, timeout=90
    )
    output = result.stdout + result.stderr
    if refuse:
        assert result.returncode != 0, (argv, output)
        assert refuse.lower() in output.lower(), (argv, output)
        if argv[0] in (CORE, SP):
            assert "Traceback" not in output, output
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


def _interrupt_disposal(boundary: str) -> None:
    """Exit the deleting process at an exact transition in the installed owner."""
    from vcs_core import _workspace_disposal as disposal

    update = disposal.Maintenance.update
    check = disposal._check_store
    release = disposal.release_locator
    finish = disposal._finish

    def stop(at: str) -> None:
        if boundary == at:
            os._exit(STOP)

    def start(owner, **fields: object) -> object:
        if "pending_disposal" in fields:
            stop("confirm")
        return update(owner, **fields)

    def erase(item, *, erase: bool = False) -> None:
        if erase:
            stop("erase")
        check(item, erase=erase)
        if erase:
            stop("erased")

    def unlink(*args: object, **kwargs: object) -> None:
        stop("locator")
        release(*args, **kwargs)
        stop("unlinked")

    def retire(*args: object, **kwargs: object) -> None:
        stop("retired")
        finish(*args, **kwargs)

    disposal.Maintenance.update = start
    disposal._check_store = erase
    disposal.release_locator = unlink
    disposal._finish = retire


def _child(action: str, *args: str) -> None:
    if action in {"cache", "inspect-cache", "pending"}:
        import shepherd as sp

        with sp.open(".", backend="copy") as ws:
            if action == "pending":
                print(ws.edit("future", "undecided").run_ref)
            elif action == "cache":
                scratch = Path(os.environ["TMPDIR"]) / "vcs-core-overlay"
                (live,) = scratch.glob(ws.ref.id + "-att-*")
                assert (live / "clones").is_dir()
                run = ws.edit("note", args[0])
                run.select()
                print(run.run_ref)
            else:
                pending, *decisions = args
                assert ws.read_text("note") == str(len(decisions))
                asset = "x" * ASSET_SIZE
                for index, selected in enumerate(decisions, start=1):
                    run = ws.runs[selected]
                    assert run.output_state == "selected"
                    assert run.read_text("note") == str(index)
                    assert run.read_text("asset") == asset
                proposal = ws.runs[pending]
                assert proposal.output_state == "unconsumed"
                assert proposal.read_text("future") == "undecided"
                assert proposal.read_text("note") == "original"
                assert proposal.read_text("asset") == asset
        return
    if action in {"select", "capture"}:
        import shepherd as sp

        with sp.open(".", backend="copy") as ws:
            if action == "select":
                ws.edit(args[0], args[1]).select()
            else:
                ws.edit(args[0], sp.FROM_CHECKOUT)
        return
    if action == "inspect-daemon":
        from dataclasses import replace

        from vcs_core._cli_ipc import live_session_info, send_session_request
        from vcs_core._ipc import session_owner_gone
        from vcs_core._posix_primitives import process_identity

        info = live_session_info()
        assert info is not None
        assert info.daemon_instance_id
        assert info.process_start
        assert process_identity(info.pid).started == info.process_start
        assert not session_owner_gone(info)
        # Keep the daemon alive and compare a previous incarnation without editing its record.
        start = info.process_start
        previous = start[:-1] + str((int(start[-1]) + 1) % 10)
        assert session_owner_gone(replace(info, process_start=previous))
        assert not session_owner_gone(replace(info, process_start=None))
        assert not session_owner_gone(replace(info, process_start="unknown"))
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

    if action == "dispose":
        _interrupt_disposal(barrier)
    elif action == "stale":
        import click

        prompt = click.prompt

        def change(*args: object, **kwargs: object) -> str:
            _run(root, dict(os.environ), *CHILD, "select", "note", "second")
            return prompt(*args, **kwargs)

        click.prompt = change
    elif action == "init":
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
            utf8 = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
            for zone, locale in (("UTC", "C"), ("Australia/Melbourne", utf8)):
                client = {**second, "VCS_CORE_HOME": first["VCS_CORE_HOME"], "TZ": zone, "LC_ALL": locale}
                _run(project, client, sys.executable, "-I", "-c", "import locale; locale.setlocale(locale.LC_ALL, '')")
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


def _info(root: Path, env: dict, identifier: str) -> dict:
    return json.loads(_run(root, env, SP, "workspace", "info", identifier, "--json"))


def _marker(project: Path) -> Path:
    (path,) = (project / ".git/vcs-core/projects").iterdir()
    return path


def _managed(project: Path, env: dict, *, asset: bool = False) -> tuple[str, Path]:
    project.mkdir()
    (project / "note").write_text("original")
    if asset:
        (project / "asset").write_bytes(b"x" * ASSET_SIZE)
    _run(project, env, *INIT)
    identifier = _marker(project).read_text().strip()
    info = _info(project.parent, env, identifier)
    assert info["workspace_id"] == identifier
    assert info["state"] == "attached"
    return identifier, Path(info["store_path"])


def _files(directory: Path) -> dict:
    return {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in directory.rglob("*") if path.is_file()}


def _fresh_after(root: Path, env: dict, initializer: tuple) -> str:
    project = root / Path(initializer[0]).name
    key, store = _managed(project, env)
    saved = project.with_suffix(".saved")
    project.rename(saved)
    project.mkdir()
    (project / "own").write_text("replacement")
    _run(project, env, "git", "init", "--quiet", "--template=")
    _run(project, env, *initializer, refuse=key)
    _run(project, env, *initializer, "--fresh-after", key)
    successor = _marker(project).read_text().strip()
    assert successor != key
    assert _info(root, env, key)["state"] == "detached"
    active = _info(root, env, successor)
    assert active["state"] == "attached"
    assert active["runs"] == []
    before = _files(project)
    _run(root, env, *DELETE, key, answer=key + "\n")
    assert not store.parent.exists()
    assert _files(project) == before
    assert _info(root, env, successor)["selected_head"] == active["selected_head"]
    assert (saved / "note").read_text() == "original"
    return successor


def _disposal(root: Path, env: dict) -> dict:
    project = root / "attached"
    key, store = _managed(project, env)
    marker = _marker(project)
    neighbor, other = _managed(root / "neighbor", env)
    _run(project, env, *CHILD, "select", "note", "first")
    pending = _run(project, env, *CHILD, "pending").strip()
    delete = (*DELETE, key)
    declined = _run(root, env, *delete, answer=neighbor + "\n", refuse="did not match")
    assert pending in declined
    assert "unpushed files: ['note']" in declined
    before = _info(root, env, key)
    stale = _run(root, env, *CHILD, "stale", project, *delete, answer=key + "\n", refuse="stale")
    assert pending in stale
    assert store.is_dir()
    assert marker.read_text().strip() == key
    after = _info(root, env, key)
    assert before["pending_runs"] == after["pending_runs"] == [pending]
    assert before["selected_head"] != after["selected_head"]
    preserved = _files(project)
    del preserved[marker]
    assert pending in _run(root, env, *delete, answer=key + "\n")
    assert not store.parent.exists()
    assert _files(project) == preserved
    assert (project / "note").read_text() == "original"
    assert (project / ".git/HEAD").is_file()
    assert other.is_dir()
    assert _info(root, env, neighbor)["state"] == "attached"
    fresh = [_fresh_after(root, env, cli) for cli in (INIT, (CORE, "init", "--adopt", "worktree", "--all"))]
    return {"attached": key, "stale_confirmation": "refused", "successors": fresh}


def _retry(root: Path, first: dict, second: dict, boundary: str, *, detached: bool) -> None:
    project = root / (("detached-" if detached else "attached-") + boundary)
    key, store = _managed(project, first)
    marker = _marker(project)
    if detached:
        project.rename(project.with_suffix(".saved"))
    stopped = subprocess.run(
        [*CHILD, "dispose", boundary, *DELETE, key],
        cwd=root,
        env=first,
        input=key + "\n",
        check=False,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert stopped.returncode == STOP, (boundary, stopped.stdout, stopped.stderr)
    assert store.exists() == (boundary in {"confirm", "erase"})
    retired = store.parent.with_name(".disposed-" + key)
    record = (retired if boundary == "retired" else store.parent) / "installation.json"
    pending = json.loads(record.read_bytes()).get("pending_disposal")
    if boundary == "confirm":
        assert pending is None
        _run(root, first, *DELETE, key, answer="wrong\n", refuse="did not match")
        assert store.is_dir()
    else:
        assert pending["workspace_id"] == key
        assert pending["token"]
        assert pending["association"] == ("detached" if detached else "attached")

    released = detached or boundary in {"unlinked", "retired"}
    assert marker.exists() != released
    if detached:
        project.mkdir()
        (project / "own").write_text("successor")
    for initializer in (INIT, (CORE, "init")):
        _run(project, second, *initializer, refuse="" if released else "VCS_CORE_HOME")
    if released:
        successor = _marker(project).read_text().strip()
        assert successor != key
        before = _files(project)
    # Another home cannot prove the replacement belongs to its own installation.
    # An interrupted prompt alone gives it no right to start a deletion.
    uncertain = detached and pending is None
    if uncertain:
        _run(root, first, *DELETE, key, answer=key + "\n", refuse="workspace association")
        assert store.is_dir()
        assert _files(project) == before
        project.rename(project.with_suffix(".successor"))
    resumed = _run(root, first, *DELETE, key, answer=key + "\n" if pending is None else "")
    assert ("Resuming the previously confirmed removal" in resumed) == (pending is not None)
    assert not store.parent.exists()
    assert not retired.exists()
    if uncertain:
        assert not project.exists()
        project.with_suffix(".successor").rename(project)
    if released:
        assert before == _files(project)
        assert _info(root, second, successor)["state"] == "attached"
    else:
        assert not marker.exists()
    original = project.with_suffix(".saved") if detached else project
    assert (original / "note").read_text() == "original"
    assert (original / ".git/HEAD").is_file()


def _disposal_retries(root: Path, first: dict, second: dict) -> dict:
    receipts = {}
    for association in ("attached", "detached"):
        detached = association == "detached"
        stops = ["confirm", "erase", "erased"]
        if not detached:
            stops.extend(("locator", "unlinked"))
        stops.append("retired")
        for boundary in stops:
            _retry(root, first, second, boundary, detached=detached)
        receipts[association] = stops
    return receipts


def _cache(root: Path, env: dict) -> dict:
    project = root / "project"
    identifier, store = _managed(project, env, asset=True)
    cache = store / "runtime/snapshots"
    scratch = Path(env["TMPDIR"]) / "vcs-core-overlay"
    pending = _run(project, env, *CHILD, "pending").strip()
    (initial,) = cache.iterdir()
    decisions = []
    fd = os.open(initial, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        for revision in ("1", "2", "3"):
            decisions.append(_run(project, env, *CHILD, "cache", revision).strip())
            assert (initial / "root/note").read_text() == "original"
            assert not list(scratch.glob(identifier + "-*"))
        _run(root, env, *DELETE, identifier, answer=identifier + "\n", refuse="active workspace renders")
    finally:
        os.close(fd)
    assert len({pending, *decisions}) == 4
    reopen = (*CHILD, "inspect-cache", pending, *decisions)
    _run(project, env, *reopen)
    (idle,) = cache.iterdir()
    assert idle != initial
    assert (idle / "root/note").read_text() == "3"
    logical = sum(path.stat().st_size for path in cache.rglob("asset"))
    assert logical == ASSET_SIZE
    cache.rename(root / "lost-renders")
    _run(project, env, *reopen)
    assert list(cache.iterdir()) == [idle]
    assert (idle / "root/asset").read_bytes() == b"x" * ASSET_SIZE
    assert (project / "note").read_text() == "original"
    assert not (project / "future").exists()
    assert not list(scratch.glob(identifier + "-*"))
    return {"idle_renders": 1, "asset_logical_bytes": logical, "pending": pending, "decisions": decisions}


def main() -> None:
    """Run one or all ownership schedules in independent generated homes."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", choices=CASES)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled for release evidence.")
    cases = CASES if args.case is None else (args.case,)
    for name in cases:
        with tempfile.TemporaryDirectory(prefix="ownership-check-") as temp:
            root = Path(temp).resolve()
            first = _env(root / "first")
            second = _env(root / "second")
            evidence: dict = {}
            if name == "daemon":
                _daemon(root, first, second)
                evidence = {"pid_reuse": "detected", "locales": 2}
            elif name == "setup":
                _setup_and_restore(root, first, second)
            elif name == "cache":
                evidence = _cache(root, first)
            elif name == "disposal":
                evidence = _disposal(root, first)
            elif name == "disposal-retry":
                evidence = _disposal_retries(root, first, second)
            else:
                _writers(root, first, first if name == "writers" else second, repair=name == "repair")
            print(
                json.dumps(
                    {
                        "case": name,
                        **evidence,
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
