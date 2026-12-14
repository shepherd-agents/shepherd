"""Owned, independent copies of closed prepared workspaces for native apply tests."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class CopyObservation:
    route: str
    seconds: float


def copy_closed_workspace(
    source: Path,
    destination: Path,
    *,
    prefer_clonefile: bool | None = None,
) -> CopyObservation:
    """Publish a complete copy atomically; leave no destination after any copy failure."""
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"closed template is not a directory: {source}")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    if any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError("closed template contains a symlink")

    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = destination.with_name(f".{destination.name}.staging-{uuid.uuid4().hex}")
    started = time.perf_counter()
    published = False
    try:
        use_clonefile = sys.platform == "darwin" if prefer_clonefile is None else prefer_clonefile
        if use_clonefile:
            try:
                subprocess.run(["cp", "-c", "-R", str(source), str(stage)], check=True, capture_output=True)
                route = "clonefile"
            except (OSError, subprocess.CalledProcessError):
                if stage.exists():
                    shutil.rmtree(stage)
                shutil.copytree(source, stage)
                route = "plain-fallback"
        else:
            shutil.copytree(source, stage)
            route = "plain"
        stage.rename(destination)
        published = True
        return CopyObservation(route=route, seconds=time.perf_counter() - started)
    except BaseException:
        if published and destination.exists():
            shutil.rmtree(destination)
        raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
