"""Confirmed, resumable retirement of one local installation.

The comparison value describes the exact history at the prompt. Once the
installation owns that consent it denies execution, removes only private data
and releases its own checkout claim last. Never rediscover the old checkout
as a target for erasure.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import TYPE_CHECKING, Literal

import pygit2
from commons_vcs.workspace import validate_workspace_id
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vcs_core._host_locks import installation_lock, worktree_lock
from vcs_core._installation import Installation, Maintenance, ResolvedInstallation, data_home, maintain_installation
from vcs_core._posix_primitives import (
    contains_mount,
    directory_fd,
    directory_info,
    read_owned_file,
    rename_exclusive,
    sync_directory,
)
from vcs_core._snapshot_cache import require_idle_renders
from vcs_core._workspace_assessment import association_state, exists, require_idle
from vcs_core._workspace_association import (
    InstallationError,
    PhysicalIdentity,
    discover_workspace,
    read_locator,
    release_locator,
)
from vcs_core._workspace_materialization import read_checkpoint
from vcs_core._world_storage_installation import default_world_storage_exists, open_existing_default_world_storage

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class _Disposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    workspace_id: str
    installation: str
    history: str
    association: Literal["attached", "detached"]
    locator: Literal["matching", "verified-detached-no-locator"]
    phase: Literal["erasing", "store_removed", "unlinking", "retired"]
    token: str = Field(pattern=r"^[a-f0-9]{64}$")


def _identity(item: ResolvedInstallation) -> str:
    return _digest(item.record.model_dump(mode="json", exclude={"pending_disposal", "carrier_scratch"}))


def _pending(item: ResolvedInstallation) -> _Disposal:
    try:
        pending = _Disposal.model_validate(item.record.pending_disposal)
    except ValidationError as exc:
        raise InstallationError("Cannot verify pending disposal evidence. Preserve this installation.") from exc
    if (
        pending.workspace_id != item.workspace_id
        or pending.installation != _identity(item)
        or (pending.association == "attached") != (pending.locator == "matching")
        or _digest([pending.installation, pending.association, pending.history]) != pending.token
    ):
        raise InstallationError("Disposal evidence disagrees with installation identity. Preserve all records.")
    return pending


def _refs(repo: pygit2.Repository) -> dict[str, str]:
    result: dict[str, str] = {}
    for name in repo.references:
        if name.startswith("refs/vcscore/readers/"):
            raise InstallationError("Close retained readers before deleting a workspace.")
        value = repo.references[name].resolve().target
        if not isinstance(value, pygit2.Oid) or not repo.odb.exists(value):
            raise InstallationError(f"Cannot verify workspace history at {name!r}.")
        result[name] = str(value)
    return result


def _history(item: ResolvedInstallation, dialect: object) -> str:
    """Cover unselected runs, retention, tasks, registration and both completion cursors."""
    repo = pygit2.Repository(str(item.store_path))
    checkpoint = read_checkpoint(repo)[0]
    heads = {"coordination": _refs(repo)}
    if default_world_storage_exists(item.store_path):
        worlds = open_existing_default_world_storage(item.store_path)
        heads["world"] = _refs(worlds.world_store.repo)
        for identifier, store in worlds.stores.items():
            heads[identifier] = _refs(store.repo)
    elif item.record.adoption:
        raise InstallationError("Missing selected world history, preserve the workspace.")
    # The dialect validates its cited traces using its pinned SQLite reader.
    # Never open SQLite files independently while another handle owns a lock.
    return _digest([heads, checkpoint, dialect])


def _tree(fd: int, *, device: int, erase: bool) -> None:
    """Stay on the same owned filesystem. Links are directory entries only."""
    current = os.fstat(fd)
    if current.st_dev != device or current.st_uid != os.getuid():
        raise InstallationError("Unverified directory in the installation. Preserve the workspace.")
    if erase and current.st_mode & 0o700 != 0o700:
        os.fchmod(fd, stat.S_IMODE(current.st_mode) | 0o700)
    for name in os.listdir(fd):
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                if not os.path.samestat(info, os.fstat(child)):
                    raise InstallationError("Workspace directory replaced during disposal.")
                _tree(child, device=device, erase=erase)
            finally:
                os.close(child)
            if erase:
                os.rmdir(name, dir_fd=fd)
        elif erase:
            os.unlink(name, dir_fd=fd)
    if erase:
        os.fsync(fd)


def _check_store(item: ResolvedInstallation, *, erase: bool = False) -> None:
    path = item.store_path
    if PhysicalIdentity.observe(path) != item.record.store_identity:
        raise InstallationError("Workspace store has been replaced. Preserve it and inspect the original.")
    if contains_mount(path):
        raise InstallationError("Workspace store contains a mount. Preserve the mounted files.")
    directory_info(path)
    with directory_fd(path) as fd:
        _tree(fd, device=item.record.root_identity.device, erase=erase)
    if erase:
        path.rmdir()
        sync_directory(item.root)


def _confirm(item: ResolvedInstallation, validate: Callable[[str], object]) -> _Disposal:
    require_idle(item)
    association = association_state(item)
    if association not in ("attached", "detached"):
        raise InstallationError("Verify the workspace association before disposal. Preserve all data.")
    prior = item.record.active_attachment
    if (
        association == "detached"
        and prior is not None
        and exists(prior.git_dir)
        and PhysicalIdentity.observe(prior.git_dir) == prior.git_identity
    ):
        raise InstallationError("Original Git administration still exists. Verify its locator before disposal.")
    if {path.name for path in item.root.iterdir()} != {"installation.json", "store"}:
        raise InstallationError("Unexpected private workspace data. Preserve and inspect the installation.")
    _check_store(item)
    require_idle_renders(item)
    if item.record.carrier_scratch is not None:
        from vcs_core._carrier_storage import verified_scratch

        verified_scratch(item)
    dialect = validate(item.workspace_id)
    history = _history(item, dialect)
    identity = _identity(item)
    return _Disposal(
        workspace_id=item.workspace_id,
        installation=identity,
        history=history,
        association="attached" if association == "attached" else "detached",
        locator="matching" if association == "attached" else "verified-detached-no-locator",
        phase="erasing",
        token=_digest([identity, association, history]),
    )


def _retired_name(workspace_id: str) -> Path:
    validate_workspace_id(workspace_id)
    return data_home() / "workspaces" / (".disposed-" + workspace_id)


def _retired(path: Path, workspace_id: str) -> _Disposal:
    """Read the same verified record after its final atomic directory move."""
    raw = read_owned_file(path / "installation.json", maximum=1_048_576)
    record = Installation.model_validate_json(raw)
    item = ResolvedInstallation(path.parent.parent, record)
    if (
        record.workspace_id != workspace_id
        or item.root != path.parent / workspace_id
        or record.root_identity != PhysicalIdentity.observe(path)
        or {entry.name for entry in path.iterdir()} != {"installation.json"}
    ):
        raise InstallationError("Retired installation evidence is uncertain. Preserve it.")
    pending = _pending(item)
    if pending.phase != "retired":
        raise InstallationError("Disposal has not completed. Preserve the record.")
    return pending


def disposal_token(workspace_id: str, *, validate: Callable[[str], object]) -> str:
    """Capture consent inputs without creating a marker or changing a workspace."""
    retired = _retired_name(workspace_id)
    if exists(retired):
        with installation_lock(retired, shared=True):
            return _retired(retired, workspace_id).token
    with maintain_installation(workspace_id) as owner:
        item = owner.installation
        if item.record.pending_disposal is not None:
            return _pending(item).token
        return _confirm(item, validate).token


def _phase(owner: Maintenance, phase: str) -> _Disposal:
    pending = _pending(owner.installation)
    updated = _Disposal.model_validate({**pending.model_dump(), "phase": phase})
    owner.update(pending_disposal=updated.model_dump(mode="json"))
    return updated


def _release(owner: Maintenance) -> None:
    item = owner.installation
    pending = _pending(item)
    if pending.association == "detached":
        return
    prior = item.record.active_attachment
    if prior is None:
        raise InstallationError("Missing original attachment. Preserve its locator.")
    location = discover_workspace(prior.project)
    if location is None:
        raise InstallationError("Verify the original checkout before releasing its locator.")
    prior.verify(location)
    if pending.phase == "unlinking" and read_locator(location) != item.workspace_id:
        # This exact unlink was already durably authorized and a successor may
        # now occupy the slot. Never acquire or release the successor's claim.
        return
    if read_locator(location) != item.workspace_id:
        raise InstallationError("Original locator was replaced before removal. Preserve the occupant.")
    with worktree_lock(location.git_dir):
        prior.verify(location)
        if (
            read_locator(location) != item.workspace_id
            or PhysicalIdentity.observe(location.locator) != item.record.locator_identity
        ):
            raise InstallationError("Cannot verify original workspace locator. Preserve it.")
        _phase(owner, "unlinking")
        release_locator(location, item.workspace_id)


def _finish(root: Path, workspace_id: str, token: str) -> None:
    if _retired(root, workspace_id).token != token:
        raise InstallationError("Confirmation does not match the retired installation.")
    (root / "installation.json").unlink()
    root.rmdir()
    sync_directory(root.parent)


def dispose(workspace_id: str, token: str, *, validate: Callable[[str], object]) -> None:
    """Execute or resume only the exact confirmed installation transition."""
    retired = _retired_name(workspace_id)
    if exists(retired):
        with installation_lock(retired):
            _finish(retired, workspace_id, token)
        return
    with maintain_installation(workspace_id) as owner:
        item = owner.installation
        begun = item.record.pending_disposal is not None
        pending = _pending(item) if begun else _confirm(item, validate)
        if pending.token != token:
            raise InstallationError("Workspace changed or confirmation is stale. Review the current history again.")
        if not begun:
            item = owner.update(pending_disposal=pending.model_dump(mode="json"))
        if pending.phase == "erasing":
            if item.record.carrier_scratch is not None:
                from vcs_core._carrier_storage import remove_scratch

                remove_scratch(item)
            if exists(item.store_path):
                _check_store(item, erase=True)
            sync_directory(item.root)
            pending = _phase(owner, "store_removed")
        if exists(item.store_path):
            raise InstallationError("Unexpected store after disposal. Preserve the occupant.")
        if pending.phase != "retired":
            _release(owner)
            _phase(owner, "retired")
        if {entry.name for entry in item.root.iterdir()} != {"installation.json"}:
            raise InstallationError("Unexpected data in retired workspace directory. Preserve it.")
        rename_exclusive(item.root, retired)
        _finish(retired, workspace_id, token)
