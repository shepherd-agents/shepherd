"""Class-form source reconstruction is disabled for all callers."""

from __future__ import annotations

from typing import Any

__all__ = [
    "ReconstructionError",
    "reconstruct_task_class",
]


class ReconstructionError(Exception):
    """Raised when task reconstruction fails."""

    def __init__(
        self,
        error_type: str,
        message: str,
        suggestion: str,
        *,
        recoverable: bool = True,
        line_number: int | None = None,
        source_snippet: str = "",
    ) -> None:
        self.error_type = error_type
        self.message = message
        self.suggestion = suggestion
        self.recoverable = recoverable
        self.line_number = line_number
        self.source_snippet = source_snippet
        super().__init__(f"{error_type}: {message}")


def reconstruct_task_class(
    source: str,
    imports: list[str] | None = None,
    extra_namespace: dict[str, Any] | None = None,
    *,
    validate: bool = True,
) -> type:
    """Refuse source before validation, imports or execution, even on a trusted host."""
    raise ReconstructionError(
        error_type="CLASS_RECONSTRUCTION_DISABLED",
        message="Legacy class reconstruction is disabled.",
        suggestion="Use a declared local task or register explicit source in a prepared workspace.",
        recoverable=False,
    )
