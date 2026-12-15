"""Own one confined launch's ordinary caught-interruption cleanup."""

from __future__ import annotations

import json
import subprocess

_INTERRUPTED_CHILD_WAIT_SECONDS = 5.0


def run_confined_process(
    command: list[str], *, cwd: str, env: dict[str, str], input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Capture one owned child; preserve an interrupt after bounded kill/reap cleanup.

    Unlike ``subprocess.run``'s special KeyboardInterrupt path, this boundary kills its
    still-live child before waiting. It makes no process-group or descendant guarantee.
    """
    if input_text is None:
        child = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    else:
        child = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        )
    try:
        stdout, stderr = child.communicate() if input_text is None else child.communicate(input_text)
    except BaseException as primary:  # launch owns the child for every caught unwind.
        errors: list[dict[str, str]] = []
        reaped = False
        try:
            if child.poll() is None:
                child.kill()
        except BaseException as exc:  # noqa: BLE001 - the original interruption remains primary.
            errors.append({"phase": "child_kill", "type": type(exc).__name__, "message": str(exc)})
        try:
            child.wait(timeout=_INTERRUPTED_CHILD_WAIT_SECONDS)
            reaped = True
        except BaseException as exc:  # noqa: BLE001 - bound cleanup and retain its exact live owner.
            errors.append({"phase": "child_reap", "type": type(exc).__name__, "message": str(exc)})
        pending_pipes = []
        for name, pipe in (
            ("stdin", getattr(child, "stdin", None)),
            ("stdout", child.stdout),
            ("stderr", child.stderr),
        ):
            if pipe is not None:
                try:
                    pipe.close()
                except BaseException as exc:  # noqa: BLE001 - pipe cleanup cannot replace the original failure.
                    pending_pipes.append(pipe)
                    errors.append(
                        {"phase": "child_pipe_close", "pipe": name, "type": type(exc).__name__, "message": str(exc)}
                    )
        diagnostic: dict[str, object] = {
            "pid": child.pid,
            "returncode": child.returncode,
            "reaped": reaped,
            "secondary_errors": errors,
        }
        if not reaped:
            # A live Popen already owns this exact child; retain it without a new public error type.
            primary.__dict__["_vcscore_interrupted_child"] = child
            diagnostic["retry_owner"] = "error._vcscore_interrupted_child"
            diagnostic["retry_action"] = "kill the owned live child if needed, then wait(timeout=5)"
        if pending_pipes:
            primary.__dict__["_vcscore_interrupted_pipes"] = tuple(pending_pipes)
            diagnostic["pipe_retry_owner"] = "error._vcscore_interrupted_pipes"
            diagnostic["pipe_retry_action"] = "close each exact pending pipe"
        primary.__dict__["_vcscore_child_cleanup"] = diagnostic
        primary.add_note("vcs-core confined child cleanup: " + json.dumps(diagnostic, sort_keys=True))
        raise
    assert child.returncode is not None
    return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
