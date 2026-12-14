"""Captured task module paths shared by registration and admitted source reads."""

from pathlib import PurePosixPath


def task_module_path(module: str) -> PurePosixPath:
    """Return the file path used for one validated dotted task module."""
    return PurePosixPath("task", *module.split(".")).with_suffix(".py")
