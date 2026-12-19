"""Placement of rebuildable carrier scratch separately from authored history."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._errors import ActivationError, InvalidRepositoryStateError
from vcs_core._host_locks import LockRank, holds_lock
from vcs_core._installation import CarrierScratch, maintain_installation
from vcs_core._lock import _holder_is_gone, _process_start_time, _read_lock
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._posix_primitives import (
    MountEntry,
    canonical_directory,
    contains_mount,
    directory_info,
    mounts_under,
    sync_directory,
)
from vcs_core._workspace_association import PhysicalIdentity

if TYPE_CHECKING:
    from vcs_core._installation import ResolvedInstallation


def _is_carrier_overlay_mount(target: Path, entry: MountEntry) -> bool:
    """Accept only managed overlay mounts at ``ground/merged`` or ``scopes/<id>/merged``."""
    if entry.root != "/" or entry.mount_point == target:
        return False
    try:
        rel = entry.mount_point.relative_to(target)
    except ValueError:
        return False
    parts = rel.parts
    if parts == ("ground", "merged"):
        ancestors: tuple[Path, ...] = (target / "ground",)
    elif len(parts) == 3 and parts[0] == "scopes" and parts[2] == "merged" and parts[1] not in {"", ".", ".."}:
        ancestors = (target / "scopes", target / "scopes" / parts[1])
    else:
        return False
    layer_root = entry.mount_point.parent
    is_fuse = (
        entry.fstype == "fuse.fuse-overlayfs"
        and entry.source == "fuse-overlayfs"
        and f"user_id={os.getuid()}" in entry.super_options
    )
    is_kernel_overlay = (
        entry.fstype == "overlay"
        and entry.source == "overlay"
        and os.geteuid() == 0
        and f"upperdir={layer_root / 'upper'}" in entry.super_options
        and f"workdir={layer_root / 'work'}" in entry.super_options
    )
    if not (is_fuse or is_kernel_overlay):
        return False
    try:
        base_dev = target.lstat().st_dev
        for parent in ancestors:
            if directory_info(parent).st_dev != base_dev:
                return False
        for sidecar in ("upper", "work"):
            if directory_info(layer_root / sidecar).st_dev != base_dev:
                return False
    except (OSError, PermissionError):
        return False
    try:
        directory_info(entry.mount_point)
    except OSError as exc:
        # A killed fuse-overlayfs daemon leaves a mountinfo record whose mount point
        # fails lstat with ENOTCONN; fusermount3 -u can still cleanly detach it.
        return is_fuse and exc.errno == errno.ENOTCONN
    return True


def _carrier_mounts(target: Path) -> tuple[MountEntry, ...]:
    """Return verified carrier overlay mounts under ``target``; fail closed on any other mount."""
    entries = mounts_under(target)
    for entry in entries:
        if not _is_carrier_overlay_mount(target, entry):
            raise InvalidRepositoryStateError("carrier scratch was replaced, preserve the occupant")
    return tuple(
        entry
        for _index, entry in sorted(
            enumerate(entries),
            key=lambda item: (-len(item[1].mount_point.parts), -item[0]),
        )
    )


def _require_no_other_active_session(
    installation: ResolvedInstallation,
    *,
    allow_current_process: bool = False,
) -> None:
    """Refuse to unmount overlays while a live or unverifiable session owns the store."""
    lock_path = installation.store_path / "session.lock"
    try:
        lock_path.lstat()
    except FileNotFoundError:
        return
    try:
        holder = _read_lock(str(lock_path))
    except ActivationError as exc:
        raise InvalidRepositoryStateError(str(exc)) from exc
    if _holder_is_gone(holder):
        return
    if not allow_current_process:
        raise InvalidRepositoryStateError("carrier scratch is in use by an active session")
    current_start = _process_start_time(os.getpid())
    if holder.pid != os.getpid() or holder.start_time is None or holder.start_time != current_start:
        raise InvalidRepositoryStateError("carrier scratch is in use by an active session")


def _unmount_carrier_mounts(
    installation: ResolvedInstallation,
    target: Path,
    mounts: tuple[MountEntry, ...],
    *,
    allow_current_process: bool = False,
) -> None:
    """Unmount verified orphaned carrier overlays non-lazily under installation ownership."""
    if not holds_lock(LockRank.INSTALLATION, installation.root):
        raise InvalidRepositoryStateError("carrier cleanup requires installation ownership")
    evidence = installation.record.carrier_scratch
    if evidence is None or evidence.path != target:
        raise InvalidRepositoryStateError("carrier scratch ownership changed before unmount")
    _require_no_other_active_session(installation, allow_current_process=allow_current_process)
    for entry in mounts:
        if (
            target.parent != canonical_directory(target.parent)
            or PhysicalIdentity.observe(target.parent) != evidence.parent
            or PhysicalIdentity.observe(target) != evidence.identity
            or not _is_carrier_overlay_mount(target, entry)
        ):
            raise InvalidRepositoryStateError("carrier scratch was replaced, preserve the occupant")
        if entry.fstype == "fuse.fuse-overlayfs":
            unmount_bin = shutil.which("fusermount3") or shutil.which("fusermount")
            if unmount_bin is None:
                raise InvalidRepositoryStateError("cannot unmount orphaned carrier overlay: fusermount3 is unavailable")
            command = [unmount_bin, "-u", str(entry.mount_point)]
        else:
            unmount_bin = shutil.which("umount")
            if unmount_bin is None:
                raise InvalidRepositoryStateError("cannot unmount orphaned carrier overlay: umount is unavailable")
            command = [unmount_bin, str(entry.mount_point)]
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise InvalidRepositoryStateError(
                f"cannot unmount orphaned carrier overlay at {entry.mount_point}: {detail}"
            )
    if contains_mount(target):
        raise InvalidRepositoryStateError("carrier scratch still contains a mount")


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


def verified_scratch(
    installation: ResolvedInstallation,
    *,
    allow_carrier_mounts: bool = False,
) -> tuple[Path, ...]:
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
    if PhysicalIdentity.observe(target) != evidence.identity:
        raise InvalidRepositoryStateError("carrier scratch was replaced, preserve the occupant")
    if allow_carrier_mounts:
        _carrier_mounts(target)
    elif contains_mount(target):
        raise InvalidRepositoryStateError("carrier scratch was replaced, preserve the occupant")
    for child in target.iterdir():
        if child.name not in {"ground", "scopes", "clones", "base-tree-oid"} or child.is_symlink():
            raise InvalidRepositoryStateError(f"unverified carrier scratch entry {child.name}")
    return (target,)


def _walk_error(error: OSError) -> None:
    raise error


def remove_scratch(
    installation: ResolvedInstallation,
    *,
    allow_current_process: bool = False,
) -> None:
    """Clean only proven idle local scratch. Keep disposal transitions in their owner."""
    if not holds_lock(LockRank.INSTALLATION, installation.root):
        raise InvalidRepositoryStateError("carrier cleanup requires installation ownership")
    for target in verified_scratch(installation, allow_carrier_mounts=True):
        if mounts := _carrier_mounts(target):
            _unmount_carrier_mounts(
                installation,
                target,
                mounts,
                allow_current_process=allow_current_process,
            )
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
        if existing := verified_scratch(item, allow_carrier_mounts=True):
            if existing == (target,):
                if mounts := _carrier_mounts(target):
                    _unmount_carrier_mounts(item, target, mounts, allow_current_process=True)
                return target
            if recovery_reasons(item):
                raise InvalidRepositoryStateError("earlier carrier scratch is required for recovery")
            remove_scratch(item, allow_current_process=True)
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
