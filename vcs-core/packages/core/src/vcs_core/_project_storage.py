"""Admission, initial adoption and existing-only project storage lookup."""

from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._host_locks import installation_lock, namespace_lock, worktree_lock
from vcs_core._installation import (
    ResolvedInstallation,
    check_project,
    resolve_installation,
    setup_installation,
    verify_attachment,
)
from vcs_core._posix_primitives import canonical_directory, publish_bytes
from vcs_core._workspace_adoption import AdoptionResult, AdoptionSource, adopt_workspace_baseline
from vcs_core._workspace_association import InstallationError, discover_workspace, verify_no_embedded_workspace
from vcs_core._workspace_external import adoption_digest
from vcs_core._workspace_materialization import read_checkpoint
from vcs_core.store import Store

if TYPE_CHECKING:
    from collections.abc import Iterator

    from vcs_core.vcscore import VcsCore


@dataclass(frozen=True)
class ProjectSetup:
    repository: Path
    workspace_id: str | None
    created: bool
    git_created: bool
    adoption: str | None
    result: AdoptionResult | None


def repository_path(workspace: str | Path) -> Path:
    """Find control storage without provisioning, or reject a missing Git association."""
    project = Path(workspace).resolve()
    resolved = resolve_installation(project)
    if resolved is not None:
        return resolved.store_path
    if discover_workspace(project) is not None:
        raise FileNotFoundError(f"Uninitialized workspace at {project}. Run `vcs-core init` first.")
    return project / ".vcscore"


def bind_store(store: Store, resolved: ResolvedInstallation) -> None:
    attachment = resolved.attachment
    if attachment is None or Path(store.repo_path) != resolved.store_path:
        raise InstallationError("Store does not match the verified attachment.")
    store._installation = resolved
    store._attachment_id = attachment.attachment_id
    store._attachment_lineage = (attachment.attachment_id, *resolved.record.predecessor_ids)


def project_store(workspace: str | Path, store: Store | None = None) -> Store:
    """Route setup's already-bound store without rediscovering an incomplete claim."""
    if store is not None and store._installation is not None:
        if store._installation.attachment is None:
            if workspace:
                raise InstallationError("Detached access does not accept a checkout path.")
            return store
        if store._installation.attachment.project != Path(workspace).resolve():
            raise InstallationError("The active attachment belongs to a different checkout.")
        return store
    if store is not None and Path(store.repo_path).name == ".vcscore":
        if discover_workspace(Path(workspace)) is not None:
            raise InstallationError(
                "Git worktrees require a verified installation. Preserve the existing .vcscore store and initialize a fresh project."
            )
        return store
    resolved = resolve_installation(Path(workspace))
    if resolved is None:
        if store is not None:
            raise InstallationError("Unverified workspace store.")
        return Store(str(repository_path(workspace)))
    selected = store or Store.open_existing(str(resolved.store_path))
    bind_store(selected, resolved)
    return selected


@contextmanager
def physical_ownership(store: Store) -> Iterator[None]:
    """Repeat discovery after acquiring cooperative ownership of this physical worktree."""
    installation = getattr(store, "_installation", None)
    if installation is None:
        yield
        return
    attached = installation.attachment
    if attached is None:
        raise InstallationError("Detached workspace has no checkout.")
    with installation_lock(installation.root), worktree_lock(attached.git_dir):
        from vcs_core._installation import open_installation

        current = open_installation(installation.workspace_id)
        location = discover_workspace(attached.project)
        if location is None or verify_attachment(current, location).attachment != attached:
            raise InstallationError("Workspace attachment changed before the write.")
        yield


def _provision(repo: Path) -> Store:
    if repo.exists():
        store = Store.open_existing(str(repo))
    else:
        repo.mkdir(mode=0o700)
        store = Store(str(repo))
    if store.is_empty:
        store.create_root_commit()
    config = repo / "config.toml"
    if not config.exists():
        publish_bytes(config, b"# Local configuration. Project settings live in vcscore.toml.\n", exclusive=True)
    return store


def _store_has_adopted_workspace_baseline(store: Store) -> bool:
    """Return true when init adoption would replace an existing baseline."""
    if store.filter_effects(effect_type="WorkspaceBaselineAdopt", substrate="filesystem", max_count=1):
        return True
    return bool(store.list_workspace_files(store.GROUND_REF))


def _separate_checkout(project: Path, prior_id: str) -> None:
    """Retire a verified former root without ever replacing a surviving locator."""
    from vcs_core._installation import maintain_installation
    from vcs_core._workspace_assessment import require_idle
    from vcs_core._workspace_association import Attachment, ensure_no_pending_restore, read_locator

    with maintain_installation(prior_id) as owner:
        item = owner.installation
        require_idle(item)
        prior = item.record.active_attachment
        if (
            prior is None
            or prior.project != project
            or prior.worktree != project
            or prior.git_dir != project / ".git"
            or item.record.pending_restore
            or prior.git_identity != prior.common_identity
        ):
            raise InstallationError("Cannot verify this former checkout. Use a new unused directory.")
        location = discover_workspace(project)
        if location is None or location.worktree != project or location.git_dir != project / ".git":
            raise InstallationError("Fresh start requires a distinct initialized Git checkout at the original root.")
        with worktree_lock(location.git_dir):
            if discover_workspace(project) != location or read_locator(location) is not None:
                raise InstallationError("A workspace already claims this checkout. Preserve it.")
            ensure_no_pending_restore(location)
            observed = Attachment.capture(location)
            if (
                observed.parent_identity != prior.parent_identity
                or prior.project_identity.device != prior.parent_identity.device
                or observed.project_identity.device != prior.project_identity.device
                or observed.project_identity == prior.project_identity
                or observed.git_identity == prior.git_identity
            ):
                raise InstallationError(
                    "Cannot prove the old checkout and administration were replaced. Use a new directory."
                )
            owner.update(active_attachment=None, predecessor_ids=(*item.record.predecessor_ids, prior.attachment_id))


def initialize_project(
    project: Path,
    *,
    adoption: AdoptionSource | None,
    explicit: bool = False,
    require_git: bool = False,
    init_git: bool = False,
    resume: str | None = None,
    fresh_after: str | None = None,
) -> ProjectSetup:
    """Both host CLIs share the same preflight, claim, adoption and publication sequence."""
    project = canonical_directory(project)
    with namespace_lock(project):
        location = discover_workspace(project)
        created_git = False
        if fresh_after is not None:
            if resume is not None or location is None:
                raise InstallationError("Use --fresh-after alone in a verified replacement Git checkout.")
            check_project(project)
            if adoption:
                adoption_digest(project, adoption)
            _separate_checkout(project, fresh_after)
        if location is None and not require_git:
            if resume is not None:
                raise InstallationError("Cannot resume a managed setup without its original worktree.")
            repo = project / ".vcscore"
            if not repo.exists():
                check_project(project)
                verify_no_embedded_workspace(project)
            if repo.is_symlink():
                raise InstallationError(f"Refusing linked standalone store {repo}")
            if adoption:
                if repo.exists() and _store_has_adopted_workspace_baseline(Store.open_existing(str(repo))):
                    raise InstallationError("This project already has an adopted filesystem baseline.")
                adoption_digest(project, adoption)
            created = not repo.exists()
            store = _provision(repo)
            result = adopt_workspace_baseline(store, project, source=adoption) if adoption else None
            return ProjectSetup(repo, None, created, False, adoption, result)
        check_project(project)
        if location is None:
            if not init_git or resume is not None:
                raise InstallationError(f"{project} is not inside a Git repository. Run `git init` first.")
            verify_no_embedded_workspace(project)
            if adoption == "git-head":
                raise InstallationError("Cannot adopt Git HEAD without a commit. Use worktree adoption.")
            if adoption:
                adoption_digest(project, adoption)
            result_git = subprocess.run(
                ["git", "init", "--template="],
                cwd=project,
                capture_output=True,
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
                check=False,
            )
            if result_git.returncode:
                raise InstallationError(f"Could not initialize Git at {project}.")
            created_git = True
        if resume is None:
            existing = resolve_installation(project)
            if existing is not None:
                return _existing(existing, explicit=explicit)

        def digest() -> str:
            return adoption_digest(project, adoption) if adoption else "none"

        inputs = digest()
        with setup_installation(
            project, adoption=adoption, inputs=inputs, resume=resume, verify_inputs=digest
        ) as setup:
            item = setup.installation
            if setup.existing:
                return _existing(item, explicit=explicit)
            try:
                if digest() != inputs:
                    raise InstallationError("Project changed during setup preflight.")
                store = _provision(item.store_path)
                bind_store(store, item)
                result = None
                if adoption:
                    if resume is None:
                        result = adopt_workspace_baseline(store, project, source=adoption)
                    else:
                        from vcs_core._workspace_adoption import resume_workspace_adoption

                        result = resume_workspace_adoption(store, project, source=adoption)
                checkpoint, _ = read_checkpoint(store._repo)
                setup.complete(checkpoint)
                return ProjectSetup(item.store_path, item.workspace_id, True, created_git, adoption, result)
            except (OSError, ValueError, RuntimeError) as exc:
                raise InstallationError(
                    f"Setup {item.workspace_id} incomplete: {exc}. "
                    f"Retry the original init with --resume {item.workspace_id}."
                ) from exc


def _existing(item: ResolvedInstallation, *, explicit: bool) -> ProjectSetup:
    if explicit:
        raise InstallationError(
            (
                f"Workspace {item.workspace_id} already has an adopted filesystem baseline. "
                if item.record.adoption
                else f"Workspace {item.workspace_id} already initialized without adoption. "
            )
            + "Baseline replacement is unsupported. "
            f"Inspect with shepherd workspace info {item.workspace_id}."
        )
    return ProjectSetup(item.store_path, item.workspace_id, False, False, item.record.adoption, None)


def detached_core(workspace_id: str, *, substrates: list[object]) -> VcsCore:
    """Construct a non-executable coordinator for store-only maintenance and inspection."""
    from vcs_core._installation import open_installation
    from vcs_core.vcscore import VcsCore

    item = open_installation(workspace_id)
    if item.record.setup_phase != "complete" or item.record.pending_disposal is not None:
        raise InstallationError("Workspace history is unavailable during setup or disposal.")
    store = Store.open_existing(str(item.store_path))
    store._installation = item
    prior = item.record.active_attachment
    store._attachment_id = prior.attachment_id if prior else None
    store._attachment_lineage = item.record.predecessor_ids
    return VcsCore("", substrates=substrates, store=store, allow_activate_init=False)


def file_control_core(workspace: str) -> VcsCore:
    """Read managed files without executing plugin discovery or activating a carrier."""
    from vcs_core import FilesystemSubstrate, MarkerSubstrate, VcsCore, build_builtin_substrate_context

    store = Store.open_existing(str(repository_path(workspace)))
    context = build_builtin_substrate_context(store, workspace=Path(workspace), config={"backend": "copy"})
    return VcsCore(
        workspace,
        store=store,
        substrates=[MarkerSubstrate(context), FilesystemSubstrate(context)],
        allow_activate_init=False,
    )
