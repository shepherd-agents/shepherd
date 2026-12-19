"""Location of rebuildable per-user host caches.

Host caches hold materialized bytes that are rebuilt from authoritative stores on demand:
the shared prepared runtime and, in the production dialect, host runtime captures. They live
under the user's cache home rather than the temporary directory, which macOS purges after a
few days of disuse and which many Linux hosts clear on boot, so a live launch is never left
without its runtime and warm state survives a quiet period.
"""

from __future__ import annotations

import os
import stat
from contextlib import suppress
from pathlib import Path

#: Environment override for the cache home; the sole test and deployment hook.
HOST_CACHE_HOME_ENV = "VCS_CORE_CACHE_HOME"


def host_cache_home() -> Path:
    """Return the resolved cache home: ``$VCS_CORE_CACHE_HOME``, else ``$XDG_CACHE_HOME``, else ``~/.cache``."""
    override = os.environ.get(HOST_CACHE_HOME_ENV)
    if override:
        base = Path(override)
        if not base.is_absolute():
            raise ValueError("host cache home override must be an absolute path")
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve(strict=True)


def owned_cache_directory(*parts: str) -> Path:
    """Create ``host_cache_home()/parts`` with owner-only directories and refuse foreign ownership."""
    path = host_cache_home()
    for part in parts:
        path = path / part
        with suppress(FileExistsError):
            path.mkdir(mode=0o700)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError(f"host cache directory {path} has unsafe ownership or mode")
    return path.resolve(strict=True)
