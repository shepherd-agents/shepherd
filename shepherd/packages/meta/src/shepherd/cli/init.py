"""``sp init`` — initialize a Shepherd workspace."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import click
from click.core import ParameterSource

WorkspaceAdoptMode = Literal["none", "git-head", "worktree"]
WorkspaceBackendOption = Literal["auto", "clonefile", "fuse", "kernel", "copy"]


@click.command()
@click.argument("path", default=".", required=False, type=click.Path(file_okay=False, path_type=Path))
@click.option(
    "--backend",
    type=click.Choice(["auto", "clonefile", "fuse", "kernel", "copy"]),
    default="auto",
    show_default=True,
    help="Filesystem carrier backend to validate with.",
)
@click.option(
    "--adopt",
    type=click.Choice(["none", "git-head", "worktree"]),
    default="worktree",
    show_default=True,
    help="Record an existing project baseline into Shepherd custody.",
)
@click.option(
    "--init-git/--no-init-git",
    default=True,
    show_default=True,
    help="Initialize a Git repository when PATH is not already inside one.",
)
@click.option("--resume", help="Resume exactly this incomplete workspace setup ID.")
@click.option("--fresh-after", metavar="OLD_ID", help="Start independent history in a verified replacement checkout.")
@click.option("--retire-setup", metavar="ID", help="Release the exact incomplete setup and preserve its evidence.")
@click.pass_context
def init(
    ctx: click.Context,
    path: Path,
    backend: WorkspaceBackendOption,
    adopt: WorkspaceAdoptMode,
    init_git: bool,
    resume: str | None,
    fresh_after: str | None,
    retire_setup: str | None,
) -> None:
    """Initialize PATH as a Shepherd workspace.

    This creates or reuses a private installation outside PATH, validates the workspace-control
    substrate, and leaves ordinary Git history untouched. Use
    ``sp package init NAME`` for package scaffolding.
    """
    if retire_setup is not None:
        from shepherd_dialect.host_bootstrap import retire_incomplete_setup as retire

        if any(
            ctx.get_parameter_source(key) is ParameterSource.COMMANDLINE
            for key in ("path", "backend", "adopt", "init_git", "resume", "fresh_after")
        ):
            raise click.UsageError("Use init --retire-setup ID without a path or setup options.")
        try:
            retire(retire_setup)
        except (OSError, RuntimeError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Retired incomplete setup {retire_setup}. Preserved the partial history.")
        return
    workspace = path.expanduser().resolve()
    if not workspace.exists():
        raise click.ClickException(f"{workspace} does not exist")
    if not workspace.is_dir():
        raise click.ClickException(f"{workspace} is not a directory")

    from shepherd_dialect import WorkspaceInitError, initialize_workspace

    try:
        result = initialize_workspace(
            workspace,
            adopt=adopt,
            explicit_adopt=ctx.get_parameter_source("adopt") is ParameterSource.COMMANDLINE,
            init_git=init_git,
            require_git=True,
            resume=resume,
            fresh_after=fresh_after,
        )
    except WorkspaceInitError as exc:
        raise click.ClickException(str(exc)) from exc
    if result.adoption and not result.already_initialized:
        _validate_workspace(workspace, backend=backend)

    click.echo(f"Initialized Shepherd workspace: {workspace}")
    click.echo(f"  git:      {'initialized' if result.git_created else 'existing'}")
    click.echo(f"  vcscore:  {result.status} ({result.workspace_id})")
    click.echo(f"  history:  {result.location} (survives project deletion)")
    click.echo(f"  backend:  {backend}")
    if not result.adoption:
        click.echo("  adoption: none. Existing files are not saved. Use a fresh project to adopt them.")
    elif result.already_initialized:
        click.echo(f"  adoption: existing {result.adoption} baseline, no new adoption")
    else:
        click.echo(f"  adoption: {result.adoption} ({result.adopted_count} filesystem change(s))")
    click.echo(f"Inspect with shepherd workspace info {result.workspace_id}")
    click.echo()
    if not result.adoption:
        return
    click.echo("For a portable proposal, run a demo you saved before initialization:")
    click.echo("  shepherd doctor")
    click.echo("  python demo.py")
    click.echo("Or run the demo directly without adding files:")
    click.echo("  shepherd demo write quickstart | python -")
    click.echo("  shepherd run changeset --latest")
    click.echo("For managed Python tasks, use shepherd runtime install and shepherd doctor python.")
    click.echo("For the Claude CLI, use shepherd doctor claude.")


def _validate_workspace(workspace: Path, *, backend: WorkspaceBackendOption) -> None:
    from shepherd_dialect.workspace_control import ShepherdWorkspace

    selected_backend = None if backend == "auto" else backend
    try:
        opened = ShepherdWorkspace.discover(workspace, activate=True, backend=selected_backend)
    except Exception as exc:
        raise click.ClickException(f"workspace initialized but activation failed: {exc}") from exc
    finally:
        close = locals().get("opened")
        if close is not None:
            close.close()


__all__ = ["init"]
