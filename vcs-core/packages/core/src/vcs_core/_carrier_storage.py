"""Placement of rebuildable carrier scratch separately from authored history."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._host_locks import LockRank, holds_lock
from vcs_core._installation import CarrierScratch, maintain_installation
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._posix_primitives import canonical_directory, contains_mount, directory_info, sync_directory
from vcs_core._workspace_association import PhysicalIdentity

if TYPE_CHECKING:
    from vcs_core._installation import ResolvedInstallation


def carrier_scratch(installation: ResolvedInstallation, base: Path | None = None) -> Path:
    """Resolve scratch for the exact verified attachment, including configured roots."""
    attachment = installation.attachment
    if attachment is None:
        raise InvalidRepositoryStateError("a detached workspace cannot acquire carrier scratch")
    if base is None:
        base = Path(tempfile.gettempdir()) / "vcs-core-overlay"
    if not base.is_absolute() or base.is_symlink():
        raise InvalidRepositoryStateError("invalid carrier scratch directory")
    resolved = base.resolve()
    if resolved.exists():
        resolved = canonical_directory(resolved)
    for boundary in (installation.data_home, attachment.worktree):
        if resolved.is_relative_to(boundary) or boundary.is_relative_to(resolved):
            raise InvalidRepositoryStateError("carrier scratch overlaps the checkout or private workspace storage")
    return resolved / f"{installation.workspace_id}-{attachment.attachment_id}"


def verified_scratch(installation: ResolvedInstallation) -> tuple[Path, ...]:
    """Locate only previously recorded scratch with unchanged physical ownership."""
    evidence = installation.record.carrier_scratch
    if evidence is None:
        return ()
    target = evidence.path
    if (
        target.is_relative_to(installation.data_home)
        or installation.data_home.is_relative_to(target)
        or target.parent != canonical_directory(target.parent)
        or PhysicalIdentity.observe(target.parent) != evidence.parent
    ):
        raise InvalidRepositoryStateError("unavailable or changed carrier scratch parent")
    try:
        directory_info(target, private=True)
    except FileNotFoundError:
        return ()
    if PhysicalIdentity.observe(target) != evidence.identity or contains_mount(target):
        raise InvalidRepositoryStateError("carrier scratch was replaced, preserve the occupant")
    for child in target.iterdir():
        if child.name not in {"ground", "scopes", "clones", "base-tree-oid"} or child.is_symlink():
            raise InvalidRepositoryStateError(f"unverified carrier scratch entry {child.name}")
    return (target,)


def _walk_error(error: OSError) -> None:
    raise error


def remove_scratch(installation: ResolvedInstallation) -> None:
    """Clean only proven idle local scratch. Keep disposal transitions in their owner."""
    if not holds_lock(LockRank.INSTALLATION, installation.root):
        raise InvalidRepositoryStateError("carrier cleanup requires installation ownership")
    for target in verified_scratch(installation):
        device = target.lstat().st_dev
        for current, directories, _files in os.walk(target, onerror=_walk_error, followlinks=False):
            for name in directories:
                path = Path(current) / name
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and (info.st_dev != device or path.is_mount()):
                    raise InvalidRepositoryStateError("carrier cleanup blocked by a mounted directory")
        if verified_scratch(installation) != (target,):
            raise InvalidRepositoryStateError("carrier scratch changed before cleanup")
        with trusted_host_file_io():
            shutil.rmtree(target)
            sync_directory(target.parent)


def create_carrier_scratch(installation: ResolvedInstallation, base: Path | None = None) -> Path:
    """Record exclusive ownership before any managed carrier fills its scratch directory."""
    from vcs_core._workspace_assessment import recovery_reasons

    target = carrier_scratch(installation, base)
    with maintain_installation(installation.workspace_id) as owner:
        item = owner.installation
        active = item.record.active_attachment
        if (
            active is None
            or installation.attachment is None
            or active.attachment_id != installation.attachment.attachment_id
            or item.root != installation.root
            or item.record.pending_restore is not None
            or item.record.pending_disposal is not None
        ):
            raise InvalidRepositoryStateError("cannot create a carrier for a stale attachment")
        if existing := verified_scratch(item):
            if existing == (target,):
                return target
            if recovery_reasons(item):
                raise InvalidRepositoryStateError("earlier carrier scratch is required for recovery")
            remove_scratch(item)
        with trusted_host_file_io():
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            parent = directory_info(target.parent)
            if parent.st_mode & 0o022 or canonical_directory(target.parent) != target.parent:
                raise PermissionError(f"unsafe carrier scratch parent at {target.parent}")
            target.mkdir(mode=0o700)
            sync_directory(target.parent)
            evidence = CarrierScratch(
                attachment_id=active.attachment_id,
                path=target,
                identity=PhysicalIdentity.observe(target),
                parent=PhysicalIdentity.observe(target.parent),
            )
        owner.update(carrier_scratch=evidence)
    return target


def release_carrier_scratch(installation: ResolvedInstallation) -> None:
    """Drop a closed copy only after the last carrier has released its live roots."""
    from vcs_core._workspace_assessment import recovery_reasons

    with maintain_installation(installation.workspace_id) as owner:
        item = owner.installation
        evidence = item.record.carrier_scratch
        if evidence is None:
            return
        if (
            installation.attachment is None
            or item.root != installation.root
            or evidence.attachment_id != installation.attachment.attachment_id
        ):
            raise InvalidRepositoryStateError("carrier scratch belongs to a different attachment")
        if recovery_reasons(item):
            return
        remove_scratch(item)
        owner.update(carrier_scratch=None)
