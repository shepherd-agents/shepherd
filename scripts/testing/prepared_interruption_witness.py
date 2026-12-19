"""Standalone host-only SIGTERM witness; usable with an isolated installed interpreter."""

# ruff: noqa: INP001,T201 -- asserting evidence fixture deliberately has no pytest dependency
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

TASK = """from shepherd import GitRepo
import json, os, time
def work(repo: GitRepo, mode: str) -> str:
    if mode == 'next':
        return repo.read('base.txt').decode()
    repo.write('child-ready.json', json.dumps({'pid': os.getpid()}).encode())
    time.sleep(180)
    return 'unreachable'
"""


def _write(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True))
    temporary.replace(path)


def _host(root: Path, backend: str, report: Path, launch: Path) -> None:
    from shepherd_dialect.host_bootstrap import initialize_workspace
    from shepherd_dialect.workspace_control import ShepherdWorkspace
    from shepherd_dialect.workspace_control.prepared_execution import ExecutableTaskAdmission
    from vcs_core.spi import ExecutionCapability

    selected_backend = "copy" if backend == "copy" else None
    if not (root / ".git").exists():
        root.mkdir(parents=True, exist_ok=True)
        (root / "base.txt").write_text("baseline\n")
        initialize_workspace(root, adopt="worktree", require_git=True, init_git=True)
    children = []
    admission_closed = []
    ready = {}
    popen = subprocess.Popen
    original_launch = ExecutionCapability.launch_confined
    original_close = ExecutableTaskAdmission.close

    def observed_popen(command, *args: object, **kwargs: object) -> subprocess.Popen:
        child = popen(command, *args, **kwargs)
        if any("_prepared_task_runner.py" in str(arg) for arg in command):
            children.append(child)
        return child

    def observed_launch(execution, *args: object, **kwargs: object) -> subprocess.CompletedProcess:
        _write(launch, {"host_pid": os.getpid(), "working_path": str(execution.working_path)})
        try:
            return original_launch(execution, *args, **kwargs)
        except KeyboardInterrupt:
            ready.update(json.loads((execution.working_path / "child-ready.json").read_text()))
            raise

    def observed_close(admission) -> None:
        original_close(admission)
        admission_closed.append(True)

    with ShepherdWorkspace.discover(root, backend=selected_backend) as workspace:
        workspace.tasks.register_source(
            task_id="interruption-witness", module="interruption_witness_task", entrypoint="work", source_text=TASK
        )
        caught = None
        with (
            patch.object(subprocess, "Popen", observed_popen),
            patch.object(ExecutionCapability, "launch_confined", observed_launch),
            patch.object(ExecutableTaskAdmission, "close", observed_close),
        ):
            try:
                workspace.run("interruption-witness", repo=workspace.git_repo(), mode="wait", placement="jail")
            except KeyboardInterrupt as exc:
                caught = exc
        assert type(caught) is KeyboardInterrupt
        assert len(children) == 1
        child = children[0]
        assert child.pid == ready["pid"], (child.pid, ready)
        assert child.returncode is not None
        try:
            os.waitpid(child.pid, os.WNOHANG)
        except ChildProcessError:
            reaped = True
        else:
            raise AssertionError("prepared child was not already reaped by the host launch path")
        try:
            os.kill(child.pid, 0)
        except ProcessLookupError:
            absent = True
        else:
            raise AssertionError("prepared child remains alive after the caught host interruption")
        assert admission_closed
        assert workspace.mg.list_orphaned_operations() == ()
        record = workspace.runs.show("@latest")
        assert record.status == "cancelled"
        assert record.terminalization.body_status == "stopped"
        assert record.terminalization.world_disposition == "discarded"
        assert record.terminalization.retained_custody is None
        assert record.outputs == {}
        assert record.task_executions[0].metadata["launch_confined_attempted"] is True
        cleanup = record.task_executions[0].metadata["child_cleanup"]
        assert cleanup["pid"] == child.pid
        assert cleanup["reaped"] is True
        assert cleanup["returncode"] == child.returncode
        assert record.error["interruption"]["admission"] == "released"
        assert record.error["interruption"]["terminal_persistence"] == "persisted"
        assert not (root / "child-ready.json").exists()
        followup = workspace.run("interruption-witness", repo=workspace.git_repo(), mode="next", placement="jail")
        assert followup.record.enforcement == "jail"
        assert followup.status == "retained"
        workspace.discard(followup.output())
        _write(
            report,
            {
                "host_pid": os.getpid(),
                "child_pid": child.pid,
                "child_returncode": child.returncode,
                "child_reaped": reaped,
                "child_absent": absent,
                "caught_type": type(caught).__name__,
                "run_ref": record.run_ref,
                "status": record.status,
                "body_status": record.terminalization.body_status,
                "world_disposition": record.terminalization.world_disposition,
                "diagnostic": record.error["interruption"],
                "followup_run_ref": followup.run_ref,
            },
        )


def _readback(root: Path, backend: str, report: Path) -> None:
    from shepherd_dialect.workspace_control import ShepherdWorkspace

    evidence = json.loads(report.read_text())
    with ShepherdWorkspace.discover(root, backend="copy" if backend == "copy" else None) as workspace:
        record = workspace.runs.show(evidence["run_ref"])
        assert record.status == "cancelled"
        assert record.terminalization.body_status == "stopped"
        assert record.terminalization.world_disposition == "discarded"
        assert not record.outputs
        assert record.terminalization.retained_custody is None
        assert record.error["type"] == "KeyboardInterrupt"
        assert record.error["interruption"] == evidence["diagnostic"]
        assert record.task_executions[0].metadata["child_cleanup"]["reaped"] is True
        assert not workspace.mg.list_orphaned_operations()
        assert workspace.runs.show(evidence["followup_run_ref"]).status == "retained"
    evidence["separate_process_readback"] = True
    _write(report, evidence)


def run_witness(root: Path, backend: str = "copy", *, python: str = sys.executable, timeout: float = 150) -> dict:
    """Launch a live prepared child, signal only its host, and verify fresh-process readback."""
    root = Path(root).resolve()
    report = root.parent / f"{root.name}-interruption.json"
    launch = root.parent / f"{root.name}-launch.json"
    for path in (report, launch):
        path.unlink(missing_ok=True)
    command = [python, "-I", str(Path(__file__).resolve())]
    from shepherd_dialect.workspace_control.runtime_release import LAYERS_ENV, default_layer_root

    env = os.environ.copy()
    # Resolve the verified layer before isolating the child's runtime cache.
    env[LAYERS_ENV] = str(default_layer_root())
    env.setdefault("VCS_CORE_HOME", str(root.parent / (root.name + "-data")))
    env.setdefault("VCS_CORE_CACHE_HOME", str(root.parent / (root.name + "-cache")))
    host = subprocess.Popen(
        [*command, "--host", str(root), "--backend", backend, "--report", str(report), "--launch", str(launch)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = None
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if host.poll() is not None:
                out, err = host.communicate()
                raise AssertionError(f"host exited before child readiness: {host.returncode}\n{out}\n{err}")
            if launch.exists():
                launched = json.loads(launch.read_text())
                carrier_ready = Path(launched["working_path"]) / "child-ready.json"
                if carrier_ready.exists():
                    try:
                        child_pid = json.loads(carrier_ready.read_text())["pid"]
                    except (FileNotFoundError, json.JSONDecodeError):
                        time.sleep(0.05)
                        continue
                    assert launched["host_pid"] == host.pid
                    assert child_pid != host.pid
                    os.kill(child_pid, 0)
                    os.kill(host.pid, signal.SIGTERM)
                    break
            time.sleep(0.05)
        else:
            raise AssertionError("prepared child did not report readiness before the deadline")
        out, err = host.communicate(timeout=timeout)
        assert host.returncode == 0, (host.returncode, out, err)
        subprocess.run(
            [*command, "--readback", str(root), "--backend", backend, "--report", str(report)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        evidence = json.loads(report.read_text())
        assert evidence["child_pid"] == child_pid
        return evidence
    finally:
        # Only bounded cleanup on a failed witness; successful evidence observes host-owned reaping.
        if host.poll() is None:
            host.kill()
            host.communicate(timeout=10)
        if child_pid is not None:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.kill(child_pid, signal.SIGKILL)


def main() -> None:
    """Run the parent witness or one of its isolated host/readback phases."""
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--host", type=Path)
    group.add_argument("--readback", type=Path)
    group.add_argument("--run", type=Path)
    parser.add_argument("--backend", choices=("copy", "default"), default="copy")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--launch", type=Path)
    args = parser.parse_args()
    if args.host:
        _host(args.host, args.backend, args.report, args.launch)
    elif args.readback:
        _readback(args.readback, args.backend, args.report)
    else:
        print(json.dumps(run_witness(args.run, args.backend), sort_keys=True))


if __name__ == "__main__":
    main()
