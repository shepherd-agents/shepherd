"""Refuse obsolete programmatic task requests at the container boundary."""

from __future__ import annotations

from typing import Any

from shepherd_runtime.device.container.io_protocol import write_error


async def _run_programmatic_task(
    task_spec: dict[str, Any],
    contexts: dict[str, Any],
) -> None:
    """Refuse class source without accessing imports, contexts or inputs."""
    write_error("Legacy class reconstruction is disabled. Use prepared registration.")


__all__ = ["_run_programmatic_task"]
