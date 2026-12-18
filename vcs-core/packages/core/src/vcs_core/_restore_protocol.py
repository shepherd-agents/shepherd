"""Exclusive same-host restoration of an installation's selected workspace.

The installation record owns the move, render grant and terminal association.
The ordinary materialization ledger protects inputs and identifies each write.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pygit2
from pydantic import BaseModel, ConfigDict, Field

from vcs_core._effect_coverage import require_file_interval, verify_file_coverage
from vcs_core._host_locks import namespace_lock, worktree_lock
from vcs_core._installation import maintain_installation, open_installation
from vcs_core._materialization_run import (
    MaterializationRun,
    MaterializationRunPhase,
    clear_materialization_run,
    materialization_run_directory,
    read_materialization_run,
    write_materialization_run,
)
from vcs_core._physical_files import creation_mask
from vcs_core._posix_primitives import (
    canonical_directory,
    private_directory,
    publish_bytes,
    read_owned_file,
    rename_exclusive,
    sync_directory,
)
from vcs_core._project_storage import detached_core
from vcs_core._regular_file import alias_key
from vcs_core._restore_administration import check_destination_parent, fresh_git, remove_staging, unused_staging
from vcs_core._workspace_assessment import association_state, exists, require_idle
from vcs_core._workspace_association import (
    Attachment,
    InstallationError,
    PhysicalIdentity,
    discover_workspace,
    ensure_no_pending_restore,
    prepare_locator,
    publish_locator,
    read_locator,
    release_locator,
)
from vcs_core._workspace_materialization import (
    checkpoint_published,
    complete_workspace,
    plan_workspace_input,
    preflight_restore,
    release_run_retention,
    render_restore,
    restore_workspace_input,
    verify_restore,
)
from vcs_core.git_store import create_or_update_reference
from vcs_core.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable

    from vcs_core._installation import Maintenance, ResolvedInstallation
    from vcs_core._workspace_association import GitLocation
    from vcs_core._workspace_materialization import FrozenWorkspaceInput
    from vcs_core.vcscore import VcsCore


class Attempt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    workspace_id: str
    attempt_id: str = Field(pattern=r"^restore-[0-9a-f]{32}$")
    attachment_id: str = Field(pattern=r"^att-[0-9a-f]{32}$")
    destination: Path
    parent: PhysicalIdentity
    unit: str
    mask: int = Field(ge=0, le=0o777)
    directory: PhysicalIdentity | None = None
    admin: PhysicalIdentity | None = None
    marker: PhysicalIdentity | None = None
    administration: dict[str, str] | None = None
    cleanup: dict[str, str] | None = None
    replaced_prefix: str | None = Field(default=None, pattern=r"^att-[0-9a-f]{32}$")
    reserved: bool = False
    render_granted: bool = False
    locator: PhysicalIdentity | None = None
    disposition: Literal["pending", "published", "retired"] = "pending"
    reason: Literal["unused", "lost"] | None = None

    @property
    def staging(self) -> Path:
        return self.destination.with_name(".vcs-core-restore-" + self.attempt_id)

    def persist(self, owner: Maintenance, **fields: object) -> Attempt:
        updated = self.model_copy(update=fields)
        owner.update(pending_restore=updated.model_dump(mode="json"))
        return updated

    def check_parent(self) -> None:
        if not self.destination.is_absolute() or PhysicalIdentity.observe(self.destination.parent) != self.parent:
            raise InstallationError("Original restore parent unavailable or changed. Reconnect it and retry.")

    def result(self) -> dict[str, object]:
        return self.model_dump(
            mode="json", include={"workspace_id", "attempt_id", "attachment_id", "disposition", "reason"}
        ) | {"path": str(self.destination)}


def _outcome_ref(identifier: str) -> str:
    if not re.fullmatch(r"restore-[0-9a-f]{32}", identifier):
        raise InstallationError("Expected an exact restore attempt ID.")
    return f"refs/vcscore/materialization-runs/{identifier}/outcome"


def _outcome(store: Store, workspace_id: str, identifier: str) -> Attempt | None:
    ref = _outcome_ref(identifier)
    if ref not in store._repo.references:
        return None
    value = store._repo.references[ref].peel(pygit2.Blob)
    attempt = Attempt.model_validate_json(value.data)
    if (
        value.data != attempt.model_dump_json().encode()
        or attempt.attachment_id != "att-" + identifier.removeprefix("restore-")
        or (attempt.disposition == "retired") != (attempt.reason is not None)
    ):
        raise InstallationError("Invalid restore outcome representation.")
    if attempt.attempt_id != identifier or attempt.workspace_id != workspace_id or attempt.disposition == "pending":
        raise InstallationError("Inconsistent restore outcome evidence.")
    return attempt


def _marker(root: Path) -> Path:
    return root / ".git" / "vcs-core" / "pending-restore"


def _verify_reservation(attempt: Attempt, root: Path) -> None:
    attempt.check_parent()
    if (
        PhysicalIdentity.observe(root) != attempt.directory
        or PhysicalIdentity.observe(root / ".git") != attempt.admin
        or PhysicalIdentity.observe(_marker(root)) != attempt.marker
        or read_owned_file(_marker(root), maximum=128) != attempt.attempt_id.encode("ascii")
    ):
        raise InstallationError("Cannot verify the exact restore reservation. Preserve both directories.")
    if fresh_git(root, attempt.workspace_id, staged=root == attempt.staging) != attempt.administration:
        raise InstallationError("Git administration changed after restore preparation.")


def _verify_detached(item: ResolvedInstallation) -> None:
    if association_state(replace(item, record=item.record.model_copy(update={"pending_restore": None}))) != "detached":
        raise InstallationError("Restore requires a verified detached workspace. Preserve the current checkout.")


def _prefix_loss(item: ResolvedInstallation, confirmation: str, *, claimed: bool = False) -> GitLocation:
    """Only an explicitly identified, replaced subdirectory under unchanged Git administration."""
    prior = item.record.active_attachment
    if prior is None or prior.attachment_id != confirmation or not prior.prefix:
        raise InstallationError("Use the exact replaced prefix attachment ID. Whole checkouts must be detached.")
    missing = not exists(prior.project)
    location = discover_workspace(prior.project.parent if missing else prior.project)
    if location is None or location.git_dir != prior.git_dir:
        raise InstallationError("Reconnect the original worktree and its Git administration.")
    ensure_no_pending_restore(location)
    if missing:
        # Only the leaf may have disappeared. Verify its original parent and
        # all administration before deriving the original locator from the prefix.
        if (
            location.project != prior.project.parent
            or location.worktree != prior.worktree
            or location.common_dir != prior.common_dir
            or PhysicalIdentity.observe(location.project) != prior.parent_identity
            or prior.parent_identity.device != prior.project_identity.device
            or PhysicalIdentity.observe(location.worktree) != prior.worktree_identity
            or PhysicalIdentity.observe(location.common_dir) != prior.common_identity
            or PhysicalIdentity.observe(location.git_dir) != prior.git_identity
            or prior.project != prior.worktree / prior.prefix
        ):
            raise InstallationError("Cannot verify the original project parent and Git administration.")
        location = replace(location, project=prior.project, git_prefix=prior.prefix)
    else:
        actual = Attachment.capture(location, attachment_id=confirmation)
        if (
            actual.project_identity == prior.project_identity
            or actual.project_identity.device != prior.project_identity.device
            or actual.model_copy(update={"project_identity": prior.project_identity}) != prior
        ):
            raise InstallationError("Cannot prove replacement of this project prefix. Preserve both histories.")
    locator = read_locator(location)
    if not (claimed and locator is None) and (
        locator != item.workspace_id or PhysicalIdentity.observe(location.locator) != item.record.locator_identity
    ):
        raise InstallationError("Cannot verify the original prefix locator.")
    return location


def _retire_prefix(owner: Maintenance, attempt: Attempt, *, first: bool) -> None:
    identifier = attempt.replaced_prefix
    assert identifier
    item = owner.installation
    prior = item.record.active_attachment
    if prior is None and identifier in item.record.predecessor_ids and not first:
        return
    location = _prefix_loss(item, identifier, claimed=not first)
    with worktree_lock(location.git_dir):
        _prefix_loss(item, identifier, claimed=not first)
        if first:
            owner.update(pending_restore=attempt.model_dump(mode="json"))
        if read_locator(location) == item.workspace_id:
            release_locator(location, item.workspace_id)
        owner.update(active_attachment=None, predecessor_ids=(*item.record.predecessor_ids, identifier))


def check_restore_history(core: VcsCore) -> None:
    if core._selected_workspace_tree() is None:
        raise InstallationError("Restore requires intact selected workspace history. Inspect the original adoption.")
    if core.list_workspace_authority_pending() or core.list_authority_settlement_pending():
        raise InstallationError("Pending workspace recovery must be resolved before restore.")
    require_file_interval(core.store.walk_pending())


def _stage(owner: Maintenance, attempt: Attempt) -> Attempt:
    attempt.check_parent()
    staging = attempt.staging
    if attempt.directory is None:
        if exists(attempt.destination):
            raise InstallationError("Destination occupied. Preserve it and retire the unused attempt.")
        staging.mkdir(mode=0o700)
        sync_directory(staging.parent)
        attempt = attempt.persist(owner, directory=PhysicalIdentity.observe(staging))
    if attempt.marker is None:
        if PhysicalIdentity.observe(staging) != attempt.directory:
            raise InstallationError("Restore staging directory changed.")
        if not list(staging.iterdir()):
            subprocess.run(
                ["git", "init", "--quiet", "--template=", "--initial-branch=main"],
                cwd=staging,
                check=True,
                env={
                    "PATH": os.environ["PATH"],
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_OPTIONAL_LOCKS": "0",
                },
            )
        if set(staging.iterdir()) != {staging / ".git"}:
            raise InstallationError("Unexpected staging files. Preserve staging for inspection.")
        administration = fresh_git(staging, attempt.workspace_id, staged=True)
        git = discover_workspace(staging)
        if git is None or git.git_dir != staging / ".git":
            raise InstallationError("Unverified Git administration during restore.")
        marker = _marker(staging)
        private_directory(marker.parent)
        if not exists(marker):
            publish_bytes(marker, attempt.attempt_id.encode("ascii"), exclusive=True)
        if read_owned_file(marker, maximum=128) != attempt.attempt_id.encode("ascii"):
            raise InstallationError("Unexpected staging marker.")
        sync_directory(staging)
        attempt = attempt.persist(
            owner,
            administration=administration,
            marker=PhysicalIdentity.observe(marker),
            admin=PhysicalIdentity.observe(git.git_dir),
        )
    if not attempt.reserved:
        if exists(staging):
            _verify_reservation(attempt, staging)
            if exists(attempt.destination):
                raise InstallationError("Destination occupied. Retire the unused attempt before choosing another path.")
            rename_exclusive(staging, attempt.destination)
        _verify_reservation(attempt, attempt.destination)
        sync_directory(attempt.destination.parent)
        attempt = attempt.persist(owner, reserved=True)
    _verify_reservation(attempt, attempt.destination)
    return attempt


def _prepare(
    core: VcsCore, attempt: Attempt, *, verify_only: bool = False
) -> tuple[MaterializationRun, FrozenWorkspaceInput]:
    store = core.store
    current = core._selected_workspace_tree()
    run = read_materialization_run(store.repo_path)
    if run is not None and (
        run.run_id != attempt.attempt_id
        or run.session_id != attempt.workspace_id
        or run.planned_unit_ids != (attempt.unit,)
    ):
        raise InstallationError("A different operation owns the materialization ledger.")
    if run is None or run.phase == MaterializationRunPhase.INTENT_RECORDED:
        if attempt.render_granted or verify_only:
            raise InstallationError("Lost protected render evidence. Preserve this installation.")
        frozen = plan_workspace_input(
            store, current, restore_attachment_id=attempt.attachment_id, restore_mask=attempt.mask
        )
        if frozen.unit_id != attempt.unit:
            raise InstallationError("Selected input changed during restore.")
        if run is None:
            run = MaterializationRun(
                attempt.workspace_id,
                attempt.attempt_id,
                time.time(),
                (attempt.unit,),
                scalar_baseline_oid=str(frozen.descriptor["scalar_baseline_oid"]),
                scalar_target_oid=str(frozen.descriptor["scalar_target_oid"]),
            )
            write_materialization_run(store.repo_path, run)
        else:
            # An interrupted preparation cannot have rendered anything.
            release_run_retention(store.repo_path, run.run_id)
        state = frozen.retain(run_id=run.run_id)
        directory = materialization_run_directory(store.repo_path, run.run_id)
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        private_directory(directory)
        run = replace(run, phase=MaterializationRunPhase.INPUTS_PROTECTED, unit_state={attempt.unit: state})
        write_materialization_run(store.repo_path, run)
    state = run.unit_state[attempt.unit]
    frozen = restore_workspace_input(store._repo, state)
    verify_file_coverage(frozen, files_only=True)
    identity = frozen.identity
    if (
        frozen.unit_id != attempt.unit
        or identity.get("restore") is not True
        or identity.get("attachment_id") != attempt.attachment_id
        or str(store._repo.references[store.GROUND_REF].target) != run.scalar_target_oid
        or run.scalar_target_oid != state.get("scalar_target_oid")
        or run.scalar_baseline_oid != state.get("scalar_baseline_oid")
        or state.get("retention_prefix") != f"refs/vcscore/materialization-runs/{attempt.attempt_id}"
        or (current is not None and (identity["head"], identity["world_oid"]) != (current.head, current.world_oid))
        or (current is None and identity["source_kind"] == "selected")
    ):
        raise InstallationError("Restore inputs disagree with the original attempt.")
    return run, frozen


def _finish(owner: Maintenance, store: Store, attempt: Attempt) -> dict[str, object]:
    """Preserve an immutable operation outcome before releasing the active ledger slot."""
    if attempt.disposition == "pending":
        raise InstallationError("Cannot finish a pending restore.")
    existing = _outcome(store, attempt.workspace_id, attempt.attempt_id)
    if existing is None:
        oid = store._repo.create_blob(attempt.model_dump_json().encode())
        create_or_update_reference(store._repo, _outcome_ref(attempt.attempt_id), oid)
    elif existing != attempt:
        raise InstallationError("Restore terminal evidence conflicts with this installation.")
    run = read_materialization_run(store.repo_path)
    if run is not None:
        if run.run_id != attempt.attempt_id or run.session_id != attempt.workspace_id:
            raise InstallationError("A later operation owns cleanup.")
        release_run_retention(store.repo_path, attempt.attempt_id)
        write_materialization_run(store.repo_path, replace(run, phase=MaterializationRunPhase.CLEANUP_COMPLETED))
        clear_materialization_run(store.repo_path)
    if attempt.disposition == "published":
        attempt.check_parent()
        if exists(attempt.destination):
            attachment = owner.installation.record.active_attachment
            location = discover_workspace(attempt.destination)
            if (
                attachment is None
                or attachment.attachment_id != attempt.attachment_id
                or location is None
                or read_locator(location) != attempt.workspace_id
                or PhysicalIdentity.observe(location.locator) != attempt.locator
            ):
                raise InstallationError("Published checkout replaced. Preserve it and inspect the original workspace.")
            attachment.verify(location)
            marker = _marker(attempt.destination)
            if exists(marker):
                _verify_reservation(attempt, attempt.destination)
                marker.unlink()
                sync_directory(marker.parent)
        else:
            owner.update(pending_restore=None)
            raise InstallationError(
                "Restore already published, but the checkout is missing. Inspect the workspace and restore elsewhere."
            )
    elif attempt.reason == "unused" and attempt.cleanup is not None:
        attempt.check_parent()
        remove_staging(attempt.staging, attempt.cleanup)
    owner.update(pending_restore=None)
    return _report(store, attempt)


def _report(store: Store, attempt: Attempt) -> dict[str, object]:
    from vcs_core._workspace_external import git_visibility
    from vcs_core._workspace_materialization import read_checkpoint

    facts = attempt.result()
    if attempt.disposition == "published":
        _, checkpoint = read_checkpoint(store._repo)
        identity = checkpoint["identity"]
        if isinstance(identity, dict) and isinstance(identity.get("physical_modes"), dict):
            facts["git"] = git_visibility(attempt.destination, identity["physical_modes"])
    return facts


def _retirement_proof(core: VcsCore, attempt: Attempt) -> tuple[str, dict[str, str] | None]:
    attempt.check_parent()
    destination = attempt.destination
    store = core.store
    run = read_materialization_run(store.repo_path)
    if attempt.reserved or attempt.render_granted:
        if (
            not attempt.reserved
            or attempt.directory is None
            or attempt.marker is None
            or attempt.admin is None
            or attempt.administration is None
            or run is None
        ):
            raise InstallationError("Incomplete reservation evidence. Preserve the original restore.")
        if not attempt.render_granted and (
            run.phase != MaterializationRunPhase.INPUTS_PROTECTED
            or run.completed_unit_ids
            or attempt.locator is not None
        ):
            raise InstallationError("Inconsistent evidence before the render grant. Preserve the original restore.")
    # A verified move can be lost before rendering. A move without a
    # durable acknowledgement cannot prove that the destination was ours.
    if attempt.render_granted or (attempt.reserved and not exists(attempt.staging)):
        if exists(destination) or exists(attempt.staging):
            raise InstallationError("Cannot prove loss of the reserved destination. Resume this exact restore.")
        _prepare(core, attempt, verify_only=True)
        reason = "lost"
    else:
        if attempt.directory is not None:
            if not exists(attempt.staging):
                raise InstallationError("Staging is unaccounted for or the original reservation is intact. Resume it.")
            if attempt.marker is not None:
                _verify_reservation(attempt, attempt.staging)
            elif PhysicalIdentity.observe(attempt.staging) != attempt.directory:
                raise InstallationError("Unverified unused staging directory.")
        if run is not None and (
            run.run_id != attempt.attempt_id
            or run.completed_unit_ids
            or run.phase not in {MaterializationRunPhase.INTENT_RECORDED, MaterializationRunPhase.INPUTS_PROTECTED}
        ):
            raise InstallationError("Cannot prove absence of physical effects.")
        original = plan_workspace_input(
            store,
            core._selected_workspace_tree(),
            restore_attachment_id=attempt.attachment_id,
            restore_mask=attempt.mask,
        )
        if original.unit_id != attempt.unit:
            raise InstallationError("Cannot prove unchanged original input.")
        reason = "unused"
        if run is not None and run.phase == MaterializationRunPhase.INPUTS_PROTECTED:
            _prepare(core, attempt, verify_only=True)
    cleanup = None
    if reason == "unused" and attempt.directory is not None:
        cleanup = unused_staging(attempt.staging, attempt.workspace_id)
    return reason, cleanup


def inspect_restore(item: ResolvedInstallation) -> dict[str, object]:
    """Explain the pending operation under the caller's shared ownership."""
    pending = Attempt.model_validate_json(json.dumps(item.record.pending_restore))
    if pending.workspace_id != item.workspace_id:
        raise InstallationError("Pending attempt belongs to a different workspace.")
    facts = pending.result()
    facts.update(phase=pending.disposition, render_granted=pending.render_granted, reserved=pending.reserved)
    if pending.disposition != "pending":
        facts["phase"] = "cleanup"
        return facts
    run = read_materialization_run(str(item.store_path))
    facts["phase"] = run.phase.value if run else "intent"
    if run is not None and pending.unit in run.unit_state:
        store = Store.open_existing(str(item.store_path))
        facts["checkpoint_published"] = checkpoint_published(store._repo, run.unit_state[pending.unit])
    try:
        _verify_detached(item)
        require_idle(item, attempt_id=pending.attempt_id)
        core = detached_core(item.workspace_id, substrates=[])
        core.begin_inspection()
        try:
            check_restore_history(core)
            facts["eligible_reason"] = _retirement_proof(core, pending)[0]
        finally:
            core.end_control()
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        facts["retirement_blocked"] = str(exc)
    return facts


def _retire(owner: Maintenance, core: VcsCore, attempt: Attempt) -> dict[str, object]:
    reason, cleanup = _retirement_proof(core, attempt)
    store = core.store
    previous = owner.installation.record.active_attachment
    retired = owner.installation.record.predecessor_ids
    if previous:
        retired += (previous.attachment_id,)
    terminal = attempt.model_copy(update={"disposition": "retired", "reason": reason, "cleanup": cleanup})
    owner.update(
        active_attachment=None,
        predecessor_ids=(*retired, attempt.attachment_id),
        pending_restore=terminal.model_dump(mode="json"),
    )
    return _finish(owner, store, terminal)


def _publish(owner: Maintenance, core: VcsCore, attempt: Attempt) -> dict[str, object]:
    store = core.store
    run, frozen = _prepare(core, attempt)
    location = discover_workspace(attempt.destination)
    if location is None or location.git_dir != attempt.destination / ".git":
        raise InstallationError("Lost the verified restore administration.")
    with worktree_lock(location.git_dir):
        _verify_reservation(attempt, attempt.destination)
        if not attempt.render_granted:
            frozen.prepare_attempts(materialization_run_directory(store.repo_path, run.run_id), attempt.destination)
            attempt = attempt.persist(owner, render_granted=True)
        state = run.unit_state[attempt.unit]
        if not checkpoint_published(store._repo, state):
            run = replace(run, phase=MaterializationRunPhase.EFFECTS_ATTEMPTED)
            write_materialization_run(store.repo_path, run)
            render_restore(
                attempt.destination, frozen, run_directory=materialization_run_directory(store.repo_path, run.run_id)
            )
            complete_workspace(store._repo, state, attempt.destination)
        verify_restore(attempt.destination, frozen)
        store._advance_materialized_to(str(run.scalar_target_oid), expected_baseline_oid=str(run.scalar_baseline_oid))
        run = replace(run, phase=MaterializationRunPhase.COMPLETION_PUBLISHED, completed_unit_ids=(attempt.unit,))
        write_materialization_run(store.repo_path, run)
        _verify_reservation(attempt, attempt.destination)
        if attempt.locator is None:
            if read_locator(location) is not None:
                raise InstallationError("A different claim occupies the destination.")
            attempt = attempt.persist(owner, locator=prepare_locator(location, attempt.workspace_id))
        publish_locator(location, attempt.workspace_id, staged=attempt.locator)
        _verify_reservation(attempt, attempt.destination)
        verified = Attachment.capture(location, attachment_id=attempt.attachment_id)
        verify_restore(attempt.destination, frozen)
        previous = owner.installation.record.active_attachment
        retired = owner.installation.record.predecessor_ids
        if previous:
            retired += (previous.attachment_id,)
        terminal = attempt.model_copy(update={"disposition": "published"})
        owner.update(
            pending_restore=terminal.model_dump(mode="json"),
            active_attachment=verified,
            predecessor_ids=retired,
            locator_identity=attempt.locator,
        )
        return _finish(owner, store, terminal)


def restore_installation(
    workspace_id: str,
    destination: Path | None,
    *,
    retire_attempt: str | None,
    validate: Callable[[str], None],
    retire_attachment: str | None = None,
) -> dict[str, object]:
    """Resume only the same operation or explicitly retire one proven failed attempt."""
    snapshot = open_installation(workspace_id)
    pending = snapshot.record.pending_restore
    if retire_attachment is not None and (retire_attempt is not None or destination is None):
        raise InstallationError("Use --retire-attachment only with a new restore destination.")
    if bool(destination) == bool(retire_attempt):
        raise InstallationError("Supply either a new destination or --retire-attempt ATTEMPT_ID.")
    if retire_attempt is not None:
        if not pending or pending.get("attempt_id") != retire_attempt:
            result = _outcome(Store.open_existing(str(snapshot.store_path)), workspace_id, retire_attempt)
            if result is None or result.disposition != "retired":
                raise InstallationError("No matching retired or pending restore. Publication cannot be retired.")
            return result.result()
        destination = Path(str(pending["destination"]))
    assert destination is not None
    if not destination.name or destination.name in {".", ".."}:
        raise InstallationError("Choose a new, unused directory name.")
    destination = canonical_directory(destination.parent) / destination.name
    with namespace_lock(destination), maintain_installation(workspace_id) as owner:
        item = owner.installation
        pending = item.record.pending_restore
        if pending is not None:
            attempt = Attempt.model_validate_json(json.dumps(pending))
            if attempt.destination != destination or attempt.workspace_id != workspace_id:
                raise InstallationError("Another destination is reserved. Resume the original restore.")
            if retire_attempt is not None and attempt.attempt_id != retire_attempt:
                raise InstallationError("The pending restore changed before retirement.")
            if attempt.disposition != "pending":
                if (attempt.disposition == "retired") != (retire_attempt is not None):
                    raise InstallationError("Resume the recorded terminal disposition.")
                return _finish(owner, Store.open_existing(str(item.store_path)), attempt)
        else:
            if retire_attempt is not None:
                raise InstallationError("The pending restore changed before retirement.")
            previous = item.record.active_attachment
            if previous and previous.project == destination and association_state(item) == "attached":
                receipt = _outcome(
                    Store.open_existing(str(item.store_path)),
                    workspace_id,
                    "restore-" + previous.attachment_id.removeprefix("att-"),
                )
                if receipt is not None and receipt.disposition == "published" and receipt.destination == destination:
                    return _report(Store.open_existing(str(item.store_path)), receipt)
        if retire_attempt is None:
            check_destination_parent(destination)
        if pending and retire_attachment is not None and retire_attachment != attempt.replaced_prefix:
            raise InstallationError("The original restore does not authorize this attachment change.")
        if pending and attempt.replaced_prefix and item.record.active_attachment:
            _prefix_loss(item, attempt.replaced_prefix, claimed=True)
        elif not pending and retire_attachment is not None:
            _prefix_loss(item, retire_attachment)
        else:
            _verify_detached(item)
        require_idle(item, attempt_id=attempt.attempt_id if pending else None)
        validate(workspace_id)
        core = detached_core(workspace_id, substrates=[])
        core.begin_inspection()
        try:
            check_restore_history(core)
            if pending is None:
                prior = item.record.active_attachment
                if (
                    prior is not None
                    and prior.parent_identity == PhysicalIdentity.observe(destination.parent)
                    and alias_key(prior.project.name) == alias_key(destination.name)
                ):
                    raise InstallationError("Choose a new directory distinct from the former checkout.")
                if exists(destination):
                    raise InstallationError("Choose a nonexistent destination outside other Git worktrees.")
                identifier = uuid.uuid4().hex
                successor = "att-" + identifier
                mask = creation_mask()
                frozen = plan_workspace_input(
                    core.store, core._selected_workspace_tree(), restore_attachment_id=successor, restore_mask=mask
                )
                verify_file_coverage(frozen, files_only=True)
                preflight_restore(destination, frozen)
                attempt = Attempt(
                    workspace_id=workspace_id,
                    attempt_id="restore-" + identifier,
                    attachment_id=successor,
                    destination=destination,
                    parent=PhysicalIdentity.observe(destination.parent),
                    unit=frozen.unit_id,
                    mask=mask,
                    replaced_prefix=retire_attachment,
                )
                if not attempt.replaced_prefix:
                    owner.update(pending_restore=attempt.model_dump(mode="json"))
            if attempt.replaced_prefix:
                _retire_prefix(owner, attempt, first=pending is None)
            if retire_attempt is not None:
                return _retire(owner, core, attempt)
            _, protected = _prepare(core, attempt)
            preflight_restore(destination, protected)
            return _publish(owner, core, _stage(owner, attempt))
        finally:
            core.end_control()
