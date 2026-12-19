"""Test-session support for owner-read-only shared-runtime trees."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def restore_owner_write(root: Path) -> int:
    """Give every real directory under ``root`` owner write again; return how many changed.

    Shared-runtime trees are owner-read-only. pytest's temporary-directory cleanup
    restores write on a failing directory but not on its parent, so a nested read-only
    tree would otherwise be left behind as ``garbage-*``. Call this only after every
    process that may hold such a tree has finished.
    """
    changed = 0
    if root.is_symlink() or not root.is_dir():
        return changed
    for directory, _subdirectories, _files in os.walk(root):
        mode = stat.S_IMODE(os.lstat(directory).st_mode)
        if mode & stat.S_IWUSR == 0:
            Path(directory).chmod(mode | stat.S_IRWXU)
            changed += 1
    return changed
