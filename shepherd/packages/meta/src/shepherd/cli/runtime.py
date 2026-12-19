"""Install the pinned interpreter for the prepared workflow."""

from __future__ import annotations

from pathlib import Path

import click


@click.group()
def runtime() -> None:
    """Manage the interpreter used by prepared tasks."""


@runtime.command()
@click.option(
    "--archive",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Verify a local copy of the pinned archive instead of downloading it.",
)
def install(archive: Path | None) -> None:
    """Install or repair the verified interpreter layer for this host.

    Use CPython 3.11 through 3.14 on a supported ARM64 host. Downloads the pinned
    CPython 3.12.13 worker interpreter if needed. Proposals, agent
    declarations and local tasks do not need this step.
    """
    from shepherd_dialect.workspace_control.runtime_readiness import HOST_HINT, require_prepared_host
    from shepherd_dialect.workspace_control.runtime_release import (
        current_release,
        install_interpreter_layer,
        verify_interpreter_layer,
    )

    try:
        require_prepared_host()
    except (RuntimeError, ValueError, OSError) as exc:
        raise click.ClickException(f"{exc}. {HOST_HINT}") from exc
    try:
        install_interpreter_layer(archive)
        tree = verify_interpreter_layer()
    except Exception as exc:
        raise click.ClickException(f"Runtime installation failed: {exc}") from exc
    release = current_release()
    click.echo(f"Verified {release.archive} (SHA-256 {release.sha256}) at {tree}")
    click.echo("Check managed Python with `shepherd doctor python`.")
