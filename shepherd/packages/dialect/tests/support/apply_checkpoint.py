"""Owned, independent copies of closed prepared workspaces for native apply tests."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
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
        # These test-only standalone stores point to their own scalar
        # object directory by absolute name. A copy must have no dependency
        # on the template, even while the template remains available.
        scalar = Path(".vcscore/objects")
        substrate_root = stage / ".vcscore/world-vectors/substrates"
        for alternate in substrate_root.glob("*.git/objects/info/alternates"):
            if not (stage / scalar).is_dir() or alternate.read_text().splitlines() != [
                str((source / scalar).resolve())
            ]:
                raise ValueError("Unexpected alternate in prepared test template")
            alternate.write_text(str((destination / scalar).resolve()) + "\n")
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
