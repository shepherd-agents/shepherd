"""Quickstart readiness checks for the Shepherd CLI."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import click

if TYPE_CHECKING:
    from shepherd.cli.init import WorkspaceBackendOption

DoctorMode = Literal["core", "claude", "python"]


@click.group(invoke_without_command=True, subcommand_metavar="[COMMAND] [ARGS]...")
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable readiness JSON.")
@click.option(
    "--backend",
    type=click.Choice(["auto", "clonefile", "fuse", "kernel", "copy"]),
    default="auto",
    show_default=True,
    help="Workspace backend to validate.",
)
@click.pass_context
def doctor(ctx: click.Context, json_output: bool, backend: WorkspaceBackendOption) -> None:
    """Check the portable workspace, declarations and proposals.

    Use doctor python for the optional worker or doctor claude for the CLI.
    No automatic downloads or provider calls.
    """
    if ctx.invoked_subcommand is not None:
        return
    _run_doctor(mode="core", json_output=json_output, backend=backend)


@doctor.command("python")
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable readiness JSON.")
@click.option("--backend", type=click.Choice(["auto", "clonefile", "fuse", "kernel", "copy"]), default="auto")
def doctor_python(json_output: bool, backend: WorkspaceBackendOption) -> None:
    """Check worker assembly, the workspace image and confined imports."""
    _run_doctor(mode="python", json_output=json_output, backend=backend)


@doctor.command("claude")
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable readiness JSON.")
@click.option(
    "--backend",
    type=click.Choice(["auto", "clonefile", "fuse", "kernel", "copy"]),
    default="auto",
    show_default=True,
    help="Workspace backend to validate.",
)
@click.option(
    "--probe",
    is_flag=True,
    help="Check Claude CLI auth under Shepherd's scrubbed config/seeding conditions "
    "(reaches the network; may briefly call the model). Not a jailed run.",
)
def doctor_claude(json_output: bool, backend: WorkspaceBackendOption, probe: bool) -> None:
    """Check whether the live Claude runtime lane is available."""
    _run_doctor(mode="claude", json_output=json_output, backend=backend, probe=probe)


def _run_doctor(*, mode: DoctorMode, json_output: bool, backend: WorkspaceBackendOption, probe: bool = False) -> None:
    checks = _core_checks(backend=backend)
    initialized = any(check["name"] == "vcscore" and check["ok"] for check in checks)
    if mode == "claude":
        checks.extend(_claude_checks(probe=probe))
    else:
        if sys.platform == "darwin" and not initialized:
            from shepherd_dialect import native_jail_available

            # Verify the Seatbelt read guard before setup without provisioning
            # storage or making a native jail a portable workflow requirement.
            verified = native_jail_available()
            checks.append(
                _check(
                    "private-storage-read-guard",
                    verified,
                    "Seatbelt denied private storage reads" if verified else "could not verify Seatbelt read denial",
                    required=False,
                )
            )
        checks.append(_check("claude", None, "run shepherd doctor claude", required=False))
    if mode == "python":
        from shepherd_dialect.workspace_control.runtime_readiness import prepared_runtime_checks

        checks.extend(_check(item.name, item.ok, item.detail) for item in prepared_runtime_checks())
        if initialized:
            checks.append(_workspace_image_check(Path.cwd()))
    else:
        checks.append(_check("prepared-python", None, "run shepherd doctor python", required=False))

    payload = {
        "mode": mode,
        "workflow": {"core": "portable-quickstart", "claude": "claude", "python": "prepared-python"}[mode],
        "checks": checks,
        "ok": all(check["ok"] or not check["required"] for check in checks),
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _emit_human(payload)
    if not payload["ok"]:
        raise SystemExit(1)


def _core_checks(*, backend: WorkspaceBackendOption) -> list[dict[str, object]]:
    cwd = Path.cwd()
    git_root = _git_root(cwd)
    checks: list[dict[str, object]] = [
        _check(
            "python",
            sys.version_info >= (3, 11),
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        ),
        _check("cwd", cwd.is_dir(), str(cwd)),
        _check("git", git_root is not None, git_root or "run `shepherd init` in a Git project"),
    ]

    from shepherd_dialect.host_bootstrap import WorkspaceInitError, workspace_repository

    try:
        vcscore = workspace_repository(cwd)
    except WorkspaceInitError as exc:
        checks.append(_check("vcscore", False, str(exc)))
    else:
        checks.append(_check("vcscore", vcscore.exists(), str(vcscore) if vcscore.exists() else "run `shepherd init`"))
    if checks[-1]["ok"]:
        checks.append(_workspace_activation_check(cwd, backend=backend))
    else:
        checks.append(_check("workspace", None, "run `shepherd init` first"))
    if checks[-1]["ok"]:
        try:
            from shepherd_dialect.workspace_control.agent_spec import writer_spec

            writer_spec()
        except Exception as exc:  # noqa: BLE001 - report broken installations.
            checks.append(_check("declarations", False, f"check the Shepherd installation: {exc}"))
            checks.append(_check("proposals", None, "blocked by declarations"))
        else:
            checks.append(_check("declarations", True, "validated the built-in writer contract"))
            checks.append(_check("proposals", True, "workspace ready for text proposals"))
    else:
        checks.extend(_check(name, None, "blocked by workspace") for name in ("declarations", "proposals"))
    return checks


def _claude_checks(*, probe: bool = False) -> list[dict[str, object]]:
    checks: list[dict[str, object]] = []
    try:
        from shepherd_dialect import native_jail_available

        jail_ok = native_jail_available()
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("native-jail", False, f"could not check native jail: {exc}"))
    else:
        checks.append(_check("native-jail", jail_ok, "available" if jail_ok else "unavailable"))

    claude_path = shutil.which("claude")
    checks.append(_check("claude-cli", claude_path is not None, claude_path or "`claude` not found on PATH"))

    # Offline: honest about what is *knowable* without a round-trip. A readable
    # but expired subscription blob is a hard fail — a jailed run cannot refresh
    # it — so a green `claude-auth` predicts a working run rather than "a blob
    # exists". `--probe` is the network-reaching confirmation under Shepherd's
    # scrubbed-config conditions (in the parent, not through the jail).
    try:
        from shepherd_dialect import claude_auth_status

        status = claude_auth_status()
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("claude-auth", False, f"could not check Claude auth: {exc}"))
    else:
        checks.append(_check("claude-auth", status.ok, status.detail))

    if probe:
        if claude_path is None:
            checks.append(_check("claude-auth-probe", False, "skipped: `claude` not on PATH"))
        else:
            try:
                from shepherd_dialect import probe_claude_auth

                probe_ok, probe_detail = probe_claude_auth()
            except Exception as exc:  # noqa: BLE001
                checks.append(_check("claude-auth-probe", False, f"probe error: {exc}"))
            else:
                checks.append(_check("claude-auth-probe", probe_ok, probe_detail))
    return checks


def _workspace_activation_check(cwd: Path, *, backend: WorkspaceBackendOption) -> dict[str, object]:
    try:
        from shepherd_dialect.workspace_control import ShepherdWorkspace
        from shepherd_dialect.workspace_control.runtime_readiness import workspace_run_ready

        selected_backend = None if backend == "auto" else backend
        with ShepherdWorkspace.discover(cwd, activate=False, backend=selected_backend) as workspace:
            from shepherd_dialect.host_bootstrap import workspace_facts

            if identifier := workspace.mg.workspace_id:
                facts = workspace_facts(identifier)
                if facts["adoption"] == "none":
                    return _check(
                        "workspace",
                        False,
                        f"{identifier} has no adopted files. Use a fresh project with shepherd init.",
                    )
                if facts.get("active") or facts.get("recovery"):
                    return _check(
                        "workspace", False, f"Close active clients and inspect shepherd workspace info {identifier}."
                    )
                if blockers := facts.get("index_blockers"):
                    return _check(
                        "workspace",
                        False,
                        f"Checkout blocked by the Git index. Resolve the entries and retry. {blockers}",
                    )
            if not workspace_run_ready(workspace):
                return _check(
                    "workspace",
                    False,
                    "Workspace blocked. Inspect 'vcs-core readiness --command shepherd.run' "
                    "and 'shepherd run list --json'. "
                    "For an interrupted seal, inspect 'shepherd run repair --seal RUN_ID'.",
                )
            workspace.tasks.list()
            if identifier:
                from shepherd_dialect.workspace_commands import validate_history

                validate_history(identifier)
    except Exception as exc:  # noqa: BLE001
        return _check("workspace", False, f"workspace access failed: {exc}")
    return _check("workspace", True, f"inspected existing store without starting backend={backend}")


def _workspace_image_check(cwd: Path) -> dict[str, object]:
    # Existing workspaces may use a captured image even when today's scratch image is healthy.
    from shepherd_dialect.workspace_control.registration_host import load_registration_host

    try:
        host = load_registration_host(cwd)
        if host is not None:
            host.captured_runtime()
    except Exception as exc:  # noqa: BLE001
        return _check(
            "workspace-image",
            False,
            f"registration image check failed: {exc}. Preserve this store and "
            "initialize a fresh directory with only your project files.",
        )
    return _check(
        "workspace-image", True, "verified stored Python image" if host is not None else "no existing Python image"
    )


def _git_root(cwd: Path) -> str | None:
    import subprocess

    if shutil.which("git") is None:
        return None
    result = subprocess.run(
        ["git", "--no-optional-locks", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _check(name: str, ok: bool | None, detail: object, *, required: bool = True) -> dict[str, object]:
    status = "untested" if ok is None else "passed" if ok else "failed"
    return {"name": name, "status": status, "ok": ok, "detail": detail, "required": required}


def _emit_human(payload: dict[str, Any]) -> None:
    click.echo(f"Shepherd doctor ({payload['workflow']})")
    for check in payload["checks"]:
        mark = check["status"]
        required = "" if check["required"] else " (optional)"
        click.echo(f"  {mark:8s} {check['name']}{required}: {check['detail']}")
    if payload["ok"]:
        click.echo("\nReady.")
    else:
        click.echo("\nNot ready.")


__all__ = ["doctor"]
