"""Check exclusive directory moves on the actual temporary filesystem of a runner."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import platform
import sys
import tempfile
from pathlib import Path


def check_directory_move(parent: Path) -> dict[str, object]:
    """Use generated directories only. Capture both sides of the refusal."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        move, flags = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform == "linux":
        move, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise RuntimeError(f"unsupported platform {sys.platform}")
    move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    move.restype = ctypes.c_int
    with tempfile.TemporaryDirectory(dir=parent) as scratch:
        root = Path(scratch)
        src, occupied, free = root / "source", root / "occupied", root / "free"
        src.mkdir()
        occupied.mkdir()
        src_inode, dst_inode = src.stat().st_ino, occupied.stat().st_ino
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            result = move(fd, b"source", fd, b"occupied", flags)
            error = ctypes.get_errno()
            if result != -1 or error != errno.EEXIST or (src.stat().st_ino, occupied.stat().st_ino) != (
                src_inode, dst_inode
            ):
                raise RuntimeError(f"exclusive directory refusal failed: {result=}, {error=}")
            if move(fd, b"source", fd, b"free", flags):
                raise OSError(ctypes.get_errno(), "exclusive directory arrival failed")
            os.fsync(fd)
            if src.exists() or free.stat().st_ino != src_inode or occupied.stat().st_ino != dst_inode:
                raise RuntimeError("moved the wrong directory")
        finally:
            os.close(fd)
        return dict(os=platform.system(), arch=platform.machine(), uid=os.getuid(), path=str(parent),
                    device=root.stat().st_dev, primitive=move.__name__, occupied="EEXIST", free="moved")


if __name__ == "__main__":
    for folder in sys.argv[1:] or [tempfile.gettempdir()]:
        print(json.dumps(check_directory_move(Path(folder).resolve(strict=True))))
