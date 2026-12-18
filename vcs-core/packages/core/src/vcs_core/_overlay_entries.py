"""Shared overlay diff entry classification."""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def validate_overlay_path(path: Path) -> None:
    """Reject ambiguous Linux mount options before building the lowerdir list."""
    if any(char in ":,\\" or ord(char) < 32 or ord(char) == 127 for char in str(path)):
        raise ValueError("overlay path contains a mount option delimiter, backslash or control character")


def unsupported_overlay_entry_kind(mode: int) -> str | None:
    """Return a user-facing unsupported kind, or None for regular files/directories."""
    if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode):
        return "character-device"
    if stat.S_ISBLK(mode):
        return "block-device"
    return "unsupported"
