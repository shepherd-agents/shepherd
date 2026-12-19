"""Manage installed history independently of the current checkout."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import click
from vcs_core import VcsCoreError
from vcs_core.runtime_api import (
    detached_core,
    disposal_token,
    dispose,
    restore_installation,
    workspace_info,
    workspace_list,
)

from shepherd_dialect.workspace_control.registration_host import registration_blockers
from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace

if TYPE_CHECKING:
    from collections.abc import Callable


def repair_trace(identifier: str) -> dict[str, object]:
    """Recover only the cited installation database, without publishing any operation."""
    from shepherd2.trace_store import SQLiteTraceStore

    with ShepherdWorkspace._maintenance(detached_core(identifier, substrates=[])) as ws:
        path = ws.trace_store_path
        if path.parent.is_symlink() or path.parent.resolve() != path.parent:
            raise RuntimeError("Unsafe trace directory. Preserve the original database.")
        import os

        before = path.lstat()
        SQLiteTraceStore.recover_existing(path)
        if not os.path.samestat(path.lstat(), before):
            raise RuntimeError("Trace identity changed. Preserve the original database.")
        facts = _history(identifier)
        return {"workspace_id": identifier, "trace": "verified", "pending_runs": facts["pending_runs"]}


def _history(identifier: str, *, digest: bool = False) -> dict[str, object]:
    runs: list[str] = []
    pending: list[str] = []
    interrupted: list[str] = []
    from shepherd2.trace_store import SQLiteTraceStore

    database = None
    with ShepherdWorkspace._inspection(detached_core(identifier, substrates=[])) as ws:
        if ws.trace_store_path.parent.is_symlink():
            raise RuntimeError("Unexpected link at the trace directory.")
        try:
            ws.trace_store_path.lstat()
        except FileNotFoundError:
            pass
        else:
            with SQLiteTraceStore.open_readonly(ws.trace_store_path) as snapshot:
                if digest:
                    database = snapshot.snapshot_digest()
        for row in ws.runs.list():
            run = ws.runs[row.run_ref]
            runs.append(row.run_ref)
            if row.status == "running":
                interrupted.append(row.run_ref)
                continue
            run.trace()
            for output in ws.runs.outputs(run_ref=run.ref):
                if output.state == "invalid":
                    raise RuntimeError(f"Unverifiable output for {row.run_ref}. Preserve the workspace.")
                if output.state == "unconsumed":
                    pending.append(row.run_ref)
        ws.tasks.list()
        registrations = registration_blockers(ws.mg)
    return {
        **({"trace_snapshot": database} if digest else {}),
        "registrations": registrations,
        "runs": runs,
        "pending_runs": pending,
        "interrupted_runs": interrupted,
    }


def validate_history(identifier: str) -> None:
    """Reject interrupted runs or registrations before offering a dependent operation."""
    history = _history(identifier)
    if history["registrations"]:
        raise RuntimeError("Resolve outstanding task registration before maintenance.")
    if history["interrupted_runs"]:
        raise RuntimeError(f"Inspect interrupted runs with shepherd run repair --workspace {identifier} --seal RUN_ID.")


def _print(facts: dict[str, object], *, machine: bool) -> None:
    if machine:
        click.echo(json.dumps(facts, sort_keys=True))
    else:
        for key, value in facts.items():
            click.echo(f"{key.replace('_', ' ')}: {value}")


def _checked(operation: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return operation()
    except (VcsCoreError, ValueError, RuntimeError, OSError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc


@click.group()
def workspace() -> None:
    """Inspect, restore or permanently remove saved work on this host."""


@workspace.command("list")
@click.option("--json", "machine", is_flag=True)
def list_workspaces(machine: bool) -> None:
    """List saved workspaces without opening a session."""
    try:
        rows = list(workspace_list())
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if machine:
        click.echo(json.dumps(rows, sort_keys=True))
    for row in [] if machine else rows:
        click.echo(f"{row['workspace_id']}  {row['state']}  {row.get('path', '')}")


def _info(identifier: str) -> dict[str, object]:
    result = workspace_info(identifier, history=_history)
    if "rollback" in str(result.get("diagnostic", "")):
        result["next"] = f"shepherd run repair --workspace {identifier} --trace"
    elif result["state"] == "disposing":
        result["next"] = f"Resume the confirmed disposal with shepherd workspace delete {identifier}."
    elif result["state"] == "incomplete":
        result["next"] = (
            f"Repeat the original init with --resume {identifier}, or inspect before using shepherd init --retire-setup {identifier}."
        )
    elif result["state"] == "unknown":
        result["next"] = (
            "Verify the original volume, checkout and Git administration before continuing. "
            "Only for a missing or replaced prefix in the original worktree, confirm its former attachment with "
            f"shepherd workspace restore {identifier} NEW_DIRECTORY --retire-attachment {result.get('attachment_id')}."
        )
    elif result.get("diagnostic") or result.get("selection_diagnostic"):
        result["next"] = "Preserve the installation and verify the missing or inconsistent evidence."
    elif result.get("interrupted_runs"):
        result["next"] = f"Inspect the exact run with shepherd run repair --workspace {identifier} --seal RUN_ID."
    elif result.get("registrations") or (result.get("recovery") and not result.get("restore")):
        result["next"] = "Resolve outstanding recovery before attempting workspace maintenance."
    elif result.get("adoption") == "none":
        result["next"] = "No adopted files. Use shepherd init in a fresh Git project to save existing files."
    elif result.get("restore_blocker"):
        result["next"] = (
            "Preserve this installation. Inspect pending effects and verify their owners before restoration."
        )
    elif result["state"] == "detached":
        result["next"] = f"shepherd workspace restore {identifier} NEW_DIRECTORY"
    elif isinstance(result.get("restore"), dict):
        import shlex

        restore = result["restore"]
        if isinstance(restore, dict):
            if restore.get("eligible_reason") or restore.get("disposition") == "retired":
                result["retire"] = f"shepherd workspace restore {identifier} --retire-attempt {restore['attempt_id']}"
            result["next"] = result.get(
                "retire", f"shepherd workspace restore {identifier} {shlex.quote(str(restore['path']))}"
            )
    return result


@workspace.command()
@click.argument("identifier", metavar="ID")
@click.option("--json", "machine", is_flag=True)
def info(identifier: str, machine: bool) -> None:
    """Inspect one installation by exact ID from any directory."""
    _print(_checked(lambda: _info(identifier)), machine=machine)


@workspace.command()
@click.argument("identifier", metavar="ID")
@click.argument("destination", metavar="[NEW_DIRECTORY]", required=False, type=click.Path(path_type=Path))
@click.option("--retire-attempt", metavar="ATTEMPT_ID")
@click.option(
    "--retire-attachment",
    metavar="ATTACHMENT_ID",
    help="Confirm loss of a replaced project prefix in the original Git worktree.",
)
@click.option("--json", "machine", is_flag=True)
def restore(
    identifier: str, destination: Path | None, retire_attempt: str | None, machine: bool, retire_attachment: str | None
) -> None:
    """Restore a detached selection or retire a proven failed restore."""
    result = _checked(
        lambda: restore_installation(
            identifier,
            destination,
            retire_attempt=retire_attempt,
            validate=validate_history,
            retire_attachment=retire_attachment,
        )
    )
    if result.get("disposition") == "retired":
        result.update(
            preserved="This retirement preserved history and project files.",
            next=f"For a detached workspace, start a new restore with shepherd workspace restore {identifier} NEW_DIRECTORY.",
        )
    _print(result, machine=machine)


def _deletion_snapshot(identifier: str) -> dict[str, object]:
    facts = workspace_info(identifier)
    if facts.get("selection_diagnostic"):
        raise RuntimeError(str(facts["selection_diagnostic"]))
    history = _history(identifier, digest=True)
    if history["registrations"] or history["interrupted_runs"]:
        raise RuntimeError("Resolve pending registration or interrupted runs before deletion.")
    return {**history, "selected_head": facts.get("selected_head"), "unpushed_files": facts.get("unpushed_files", [])}


@workspace.command("delete")
@click.argument("identifier", metavar="ID")
def delete_workspace(identifier: str) -> None:
    """Permanently remove one local history. The checkout and user Git data stay in place."""
    report: dict[str, object] = {}

    def capture(key: str) -> dict[str, object]:
        consent = _deletion_snapshot(key)
        report.update(workspace_info(key), **{k: v for k, v in consent.items() if k != "trace_snapshot"})
        return consent

    try:
        token = disposal_token(identifier, validate=capture)
        if report:
            click.echo("This permanently removes the selected history, runs, tasks and undecided proposals.")
            click.echo("Checkout files, Git history and shared runtimes will stay in place.")
            _print(report, machine=False)
            if (
                click.prompt(
                    "Type the full workspace ID to delete this history", type=str, default="", show_default=False
                )
                != identifier
            ):
                raise click.ClickException("Confirmation did not match. History preserved.")
        else:
            click.echo(f"Resuming the previously confirmed removal of {identifier}.")
        dispose(identifier, token, validate=_deletion_snapshot)
    except (VcsCoreError, ValueError, RuntimeError, OSError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Removed local history for {identifier}.")
