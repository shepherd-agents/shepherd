"""Reject all class reconstruction before inspecting caller-supplied values."""

from __future__ import annotations

from typing import Any

from shepherd_runtime.task.reconstruction import ReconstructionError


def secure_reconstruct_task_class(
    source: str,
    imports: list[str] | None = None,
    extra_namespace: dict[str, Any] | None = None,
    *,
    allowed_imports: frozenset[str] = frozenset(),
) -> type:
    """No import policy enables legacy class reconstruction."""
    raise ReconstructionError(
        error_type="CLASS_RECONSTRUCTION_DISABLED",
        message="Legacy class reconstruction is disabled.",
        suggestion="Use declared tasks or prepared registration.",
        recoverable=False,
    )
