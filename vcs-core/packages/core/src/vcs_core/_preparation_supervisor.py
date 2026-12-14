"""Trusted one-worker supervisor, executable with isolated Python and stdlib only.

The parent owns stdin as a lifetime pipe. This process outlives parent failure,
reaps its own jailed worker and seals a receipt outside the worker's read profile.
No PID loaded from a receipt is ever signalled.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any


def _owner_lost() -> bool:
    try:
        return os.read(0, 1) == b""
    except BlockingIOError:
        return False


def _profile(root: str, runtime_root: str | None = None) -> str:
    quoted = json.dumps(root, ensure_ascii=False)
    runtime = json.dumps(runtime_root or root, ensure_ascii=False)
    lines = [
        "(version 1)",
        "(deny default)",
        f"(allow process-exec (subpath {runtime}))",
        "(deny process-fork)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
        '(allow file-read* (literal "/"))',
        '(allow file-read* (subpath "/System/Library") (subpath "/usr/lib"))',
        '(allow file-read* file-write* (literal "/dev/null"))',
        '(allow file-read* (literal "/dev/urandom") (literal "/dev/random"))',
        f"(allow file-read* (subpath {quoted}))",
    ]
    if runtime_root is not None and runtime_root != root:
        lines.append(f"(allow file-read* (subpath {runtime}))")
    return "\n".join(lines) + "\n"


def _component(path: str, task: Path, runtime: Path) -> Path:
    """Mirror of ``_preparation.launch_component``: ``task`` paths are private, the rest shared."""
    return task if path == "task" or path.startswith("task/") else runtime


def _hold_runtime_lock(path: str, deadline_ns: int) -> int:
    """Take this process's own shared lock on the runtime generation before the worker starts.

    ``flock`` locks belong to open file descriptions, so the descriptor inherited from the
    parent is released the moment the parent unlocks it. A descriptor opened here keeps the
    generation held for exactly the worker's lifetime, whatever the parent does.
    """
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic_ns() >= deadline_ns:
                    raise
                time.sleep(0.01)
    except BaseException:
        os.close(fd)
        raise


def supervise(config: dict[str, Any], directory: Path) -> dict[str, Any]:
    """Collect bounded streams with a deadline independent of the caller's lifetime."""
    root = Path(config["root"])
    runtime_root = Path(config["runtime_root"])
    os.fstat(config["runtime_lock_fd"])  # the inherited shared-runtime lock must be live
    limits = config["limits"]
    start = config["start_ns"]
    deadline = start + limits["wall_ms"] * 1_000_000
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    counts = {"stdout": 0, "stderr": 0}
    process: subprocess.Popen[bytes] | None = None
    runtime_lock: int | None = None
    outcome = "exited"
    clean = True
    streams = []
    os.set_blocking(0, False)
    try:
        if _owner_lost() or (directory / "cancel.json").exists():
            outcome = "cancelled"
        elif time.monotonic_ns() >= deadline:
            outcome = "timed_out"
        else:
            runtime_lock = _hold_runtime_lock(config["runtime_lock_path"], deadline)
            paths = [str(_component(path, root, runtime_root) / path) for path in config["import_paths"]]
            code = "import sys,json,runpy;sys.path[:]=json.loads(sys.argv[1]);runpy.run_path(sys.argv[2],run_name='__main__')"
            argv = [
                "/usr/bin/sandbox-exec",
                "-p",
                _profile(str(root), str(runtime_root)),
                str(runtime_root / config["interpreter"]),
                "-I",
                "-S",
                "-B",
                "-c",
                code,
                json.dumps(paths),
                str(_component(config["bootstrap"], root, runtime_root) / config["bootstrap"]),
            ]
            if config["profile"] == "linux-glibc-cpython312-nochild.v1":
                helper = Path(__file__).with_name("_preparation_linux.py")
                argv = [
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    str(helper),
                    str(runtime_root),
                    json.dumps(argv[3:]),
                    str(root),
                ]
            process = subprocess.Popen(
                argv,
                cwd=root / config["cwd"],
                env={"PATH": "/usr/bin:/bin", "LANG": "C", **config["environment"]},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=True,
            )
            assert process.stdin is not None
            assert process.stdout is not None
            assert process.stderr is not None
            streams = [process.stdin, process.stdout, process.stderr]
            pending = memoryview(base64.b64decode(config["stdin"], validate=True))
            with selectors.DefaultSelector() as selector:
                for stream in streams:
                    os.set_blocking(stream.fileno(), False)
                selector.register(process.stdout, selectors.EVENT_READ, "stdout")
                selector.register(process.stderr, selectors.EVENT_READ, "stderr")
                if pending:
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    process.stdin.close()
                while selector.get_map() or process.poll() is None:
                    if _owner_lost() or (directory / "cancel.json").exists():
                        outcome = "cancelled"
                        break
                    if time.monotonic_ns() >= deadline:
                        outcome = "timed_out"
                        break
                    for key, _events in selector.select(timeout=0.01):
                        if key.data == "stdin":
                            try:
                                written = os.write(key.fd, pending[:8192])
                                pending = pending[written:]
                            except BrokenPipeError:
                                pending = memoryview(b"")
                            if not pending:
                                selector.unregister(key.fileobj)
                                process.stdin.close()
                        else:
                            name = key.data
                            limit = limits[name + "_bytes"]
                            chunk = os.read(key.fd, min(8192, limit - counts[name] + 1))
                            if not chunk:
                                selector.unregister(key.fileobj)
                            else:
                                counts[name] += len(chunk)
                                buffers[name].extend(chunk[: max(0, limit - len(buffers[name]))])
                                if counts[name] > limit:
                                    outcome = "output_limit"
                                    break
                    if outcome == "output_limit":
                        break
    except OSError:
        outcome = "launch_failed" if process is None else "supervision_failed"
    except Exception:  # noqa: BLE001 - preserve cleanup on unexpected supervisor failures
        outcome = "supervision_failed"
    finally:
        if process is not None:
            # No fork is allowed. Reap the actual child, never a persisted PID.
            cleanup_deadline = time.monotonic() + limits["cleanup_ms"] / 1000
            try:
                # In this no-child profile a reaped leader has no surviving
                # descendants. Never signal its now-reusable numeric identity.
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                # A signal can fail during exit. It proves neither termination nor
                # continued life; still reap the owned child within the same budget.
                pass
            try:
                process.wait(timeout=max(0, cleanup_deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired):
                clean = False
            for stream in streams:
                try:
                    stream.close()
                except OSError:
                    clean = False
        if runtime_lock is not None:
            # The worker is reaped; only now may the generation lose this holder.
            fcntl.flock(runtime_lock, fcntl.LOCK_UN)
            os.close(runtime_lock)
    return {
        "schema": "vcs_core.preparation_result.v2",
        "residue_ref": config["residue_ref"],
        "attempt_id": config["attempt_id"],
        "request_digest": config["request_digest"],
        "profile": config["profile"],
        "outcome": outcome,
        "returncode": None if process is None else process.returncode,
        "stdout": base64.b64encode(buffers["stdout"]).decode("ascii"),
        "stderr": base64.b64encode(buffers["stderr"]).decode("ascii"),
        "stdout_bytes": counts["stdout"],
        "stderr_bytes": counts["stderr"],
        "elapsed_ms": (time.monotonic_ns() - start) // 1_000_000,
        "cleanup": {
            "state": "clean" if clean else "retry_required",
            "residue_ref": None if clean else config["residue_ref"],
        },
    }


def main() -> None:
    """Use only host-installed helper modules; no worker search path is imported here."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if TYPE_CHECKING:
        from vcs_core._preparation_io import control_lock, read_record, write_record
    else:
        from _preparation_io import control_lock, read_record, write_record

    directory = Path(sys.argv[1])
    config = read_record(directory / "launch.json")
    result = supervise(config, directory)
    with control_lock(directory):
        if _owner_lost() or (directory / "cancel.json").exists():
            result["outcome"] = "cancelled"
        write_record(directory / "result.json", result)


if __name__ == "__main__":
    main()
