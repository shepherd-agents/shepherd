"""Shepherd CLI — command-line tools for the Shepherd framework."""

from __future__ import annotations

import click
from shepherd_dialect.cli import run, task
from shepherd_dialect.workspace_commands import workspace

from shepherd import __version__
from shepherd.cli.demo import demo
from shepherd.cli.doctor import doctor
from shepherd.cli.init import init
from shepherd.cli.package import package
from shepherd.cli.runtime import runtime


@click.group()
@click.version_option(version=__version__)
def main() -> None:
    """Shepherd — effect-based AI agent framework."""


main.add_command(init)
main.add_command(workspace)
main.add_command(package)
main.add_command(doctor)
main.add_command(runtime)
main.add_command(demo)
main.add_command(run)
main.add_command(task)

__all__ = ["main"]
