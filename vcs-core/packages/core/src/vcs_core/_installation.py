"""Durable workspace access. Only setup may provision an installation."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from commons_vcs.workspace import validate_workspace_id
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from vcs_core._host_cache import HOST_CACHE_HOME_ENV
from vcs_core._host_locks import LockRank, holds_lock, installation_lock, namespace_lock, worktree_lock
from vcs_core._identity import read_ground_world_id
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._posix_primitives import (
    canonical_directory,
    directory_info,
    private_directory,
    publish_bytes,
    read_owned_file,
    rename_exclusive,
)
from vcs_core._regular_file import alias_key
from vcs_core._workspace_association import (
    Attachment,
    GitLocation,
    InstallationError,
    PhysicalIdentity,
    VerifiedAttachment,
    discover_workspace,
    ensure_no_pending_restore,
    prepare_locator,
    publish_locator,
    read_locator,
    release_locator,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DATA_HOME_ENV = "VCS_CORE_HOME"
_RECORD = "installation.json"
_MAX_RECORD = 1_048_576
SetupPhase = Literal["intent", "claiming", "claimed", "complete", "retired"]


class CarrierScratch(BaseModel):
    """Identity of the rebuildable working copy that may outlive a lost process."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    attachment_id: str = Field(pattern=r"^att-[0-9a-f]{32}$")
    path: Path
    identity: PhysicalIdentity
    parent: PhysicalIdentity


class Installation(BaseModel):
    """One installation identity and its exclusive, durable transitions."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: Literal[1]
    workspace_id: str
    store_path: Path
    root_identity: PhysicalIdentity
    operation_id: str = Field(pattern=r"^setup-[0-9a-f]{32}$")
    adoption: str | None
    inputs: str = Field(min_length=1)
    original_attachment: Attachment
    setup_phase: SetupPhase = "intent"
    locator_identity: PhysicalIdentity | None = None
    store_identity: PhysicalIdentity | None = None
    ground_world_id: str | None = None
    initial_checkpoint: str | None = None
    active_attachment: Attachment | None = None
    predecessor_ids: tuple[str, ...] = ()
    carrier_scratch: CarrierScratch | None = None
    pending_restore: dict[str, object] | None = None
    pending_disposal: dict[str, object] | None = None

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        validate_workspace_id(self.workspace_id)
        if self.adoption not in {None, "git-head", "worktree"}:
            raise ValueError("unsupported adoption mode")
        if not self.store_path.is_absolute() or self.store_path.parent.name != self.workspace_id:
            raise ValueError("invalid installation location")
        if self.setup_phase == "complete":
            if self.store_identity is None or not self.ground_world_id or self.locator_identity is None:
                raise ValueError("incomplete installation identity")
            if self.adoption and not self.initial_checkpoint:
                raise ValueError("expected verified initial checkpoint")
        elif (
            self.active_attachment is not None
            or self.carrier_scratch is not None
            or self.pending_restore is not None
            or self.pending_disposal is not None
            or self.predecessor_ids
        ):
            raise ValueError("incomplete setup cannot authorize an attachment or maintenance")
        if self.setup_phase in {"claiming", "claimed"} and self.locator_identity is None:
            raise ValueError("missing setup claim identity")
        if self.pending_disposal is not None and self.pending_restore is not None:
            raise ValueError("restore and disposal cannot both be pending")
        evidence = self.carrier_scratch
        if evidence is not None and (
            not evidence.path.is_absolute()
            or evidence.path.name != f"{self.workspace_id}-{evidence.attachment_id}"
            or (
                evidence.attachment_id not in self.predecessor_ids
                and (self.active_attachment is None or self.active_attachment.attachment_id != evidence.attachment_id)
            )
        ):
            raise ValueError("carrier scratch disagrees with installation lineage")
        if len(set(self.predecessor_ids)) != len(self.predecessor_ids):
            raise ValueError("duplicate predecessor identities")
        if self.active_attachment and self.active_attachment.attachment_id in self.predecessor_ids:
            raise ValueError("retired attachment cannot become active")
        return self


@dataclass(frozen=True)
class ResolvedInstallation:
    """An existing private location and, for verified checkout access only, an attachment."""

    data_home: Path
    record: Installation
    attachment: VerifiedAttachment | None = None

    @property
    def workspace_id(self) -> str:
        return self.record.workspace_id

    @property
    def store_path(self) -> Path:
        return self.record.store_path

    @property
    def root(self) -> Path:
        return self.store_path.parent


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _canonical_target(path: Path) -> Path:
    """Resolve existing directory spelling without creating any missing component."""
    if not path.is_absolute() or ".." in path.parts:
        raise InstallationError(f"expected an absolute workspace control path, got {path}")
    ancestor = path
    while not _exists(ancestor):
        ancestor = ancestor.parent
    if stat.S_ISLNK(ancestor.lstat().st_mode):
        raise InstallationError(f"refusing a linked workspace control directory at {ancestor}")
    return canonical_directory(ancestor) / path.relative_to(ancestor)


def _cache_home() -> Path:
    override = os.environ.get(HOST_CACHE_HOME_ENV)
    if override is not None:
        return _canonical_target(Path(override))
    xdg = Path(os.environ.get("XDG_CACHE_HOME", ""))
    return _canonical_target(xdg if xdg.is_absolute() else Path.home() / ".cache")


def _disjoint(left: Path, right: Path) -> bool:
    return not left.is_relative_to(right) and not right.is_relative_to(left)


def _check_location(root: Path) -> None:
    for candidate in (root, *root.parents):
        if _exists(candidate / ".git"):
            raise InstallationError(
                f"workspace control path {root} is under Git, choose an independent absolute override"
            )
        if candidate.name == ".git" or _exists(candidate / ".vcscore"):
            raise InstallationError(f"workspace control path overlaps an existing repository at {candidate}")


def data_home() -> Path:
    """Validate private placement without provisioning the home or probing temp files."""
    raw = Path(os.environ.get(DATA_HOME_ENV, str(Path.home() / ".vcs-core")))
    home = _canonical_target(raw)
    cache = _cache_home()
    temps = {
        Path(value).resolve()
        for value in (os.environ.get("TMPDIR"), os.environ.get("TMP"), os.environ.get("TEMP"), tempfile.tempdir, "/tmp")
        if isinstance(value, str) and value
    }
    if not _disjoint(home, cache) or any(
        temp.is_relative_to(home)
        or not _disjoint(home, temp / "vcs-core-overlay")
        or (home.is_relative_to(temp) and home.relative_to(temp).parts[0].startswith("vcscore-selected-task-"))
        for temp in temps
    ):
        raise InstallationError(
            "VCS_CORE_HOME must be disjoint from host caches and must not contain temporary storage"
        )
    _check_location(home)
    if HOST_CACHE_HOME_ENV in os.environ:
        _check_location(cache)
    if _exists(home):
        directory_info(home, private=True)
    return home


def check_project(project: Path) -> None:
    """Validate a prospective project before initializing Git or creating private state."""
    path = _canonical_target(project.absolute())
    if not _disjoint(path, data_home()) or not _disjoint(path, _cache_home()):
        raise InstallationError("project overlaps private workspace storage or cache")
    if any(alias_key(part).startswith(".vcs-core-restore-") for part in path.parts):
        raise InstallationError(f"reserved workspace restore staging name at {path}")
    if _exists(path / ".vcscore"):
        raise InstallationError(f"existing .vcscore at {path}, preserve the old store and start in a fresh project")


def _installation_root(home: Path, workspace_id: str) -> Path:
    root = home / "workspaces" / validate_workspace_id(workspace_id)
    for path in (home, root.parent, root):
        directory_info(path, private=True)
    return root


def _encode(record: Installation) -> bytes:
    return (
        json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _load(root: Path) -> ResolvedInstallation:
    try:
        data = read_owned_file(root / _RECORD, maximum=_MAX_RECORD)
        record = Installation.model_validate_json(data)
    except (OSError, ValidationError) as exc:
        raise InstallationError(
            f"cannot verify installation {root.name}, preserve the installation and inspect its state"
        ) from exc
    if (
        record.workspace_id != root.name
        or record.store_path != root / "store"
        or record.root_identity != PhysicalIdentity.observe(root)
        or _encode(record) != data
    ):
        raise InstallationError(f"installation {root.name} was moved, copied or changed")
    return ResolvedInstallation(root.parent.parent, record)


def _verify_store(resolved: ResolvedInstallation) -> None:
    record = resolved.record
    if record.setup_phase != "complete":
        return
    path = resolved.store_path
    try:
        directory_info(path)
        if PhysicalIdentity.observe(path) != record.store_identity:
            raise InstallationError(f"store replaced for {record.workspace_id}")
        read_owned_file(path / "identity.json", maximum=8192)
        if read_ground_world_id(str(path)) != record.ground_world_id:
            raise InstallationError(f"ground identity mismatch for {record.workspace_id}")
    except OSError as exc:
        raise InstallationError(f"missing or unsafe underlying store for {record.workspace_id}") from exc


def open_installation(workspace_id: str) -> ResolvedInstallation:
    """Inspect by exact ID without consulting the old checkout or activating a session."""
    root = _installation_root(data_home(), workspace_id)
    with installation_lock(root, shared=True):
        resolved = _load(root)
        if resolved.record.pending_disposal is None:
            _verify_store(resolved)
        return resolved


def installation_ids() -> tuple[str, ...]:
    """List possible entries without making any unreadable one hide healthy neighbors."""
    parent = data_home() / "workspaces"
    if not _exists(parent):
        return ()
    directory_info(parent, private=True)
    return tuple(sorted(path.name for path in parent.iterdir() if path.name.startswith("ws-")))


def list_installations() -> tuple[ResolvedInstallation, ...]:
    """Read all private identities or fail if a claim cannot be verified."""
    home = data_home()
    result = []
    for workspace_id in installation_ids():
        root = _installation_root(home, workspace_id)
        with installation_lock(root, shared=True):
            result.append(_load(root))
    return tuple(result)


def _unsupported_schema_version(root: Path) -> bool:
    """True only for an owned installation record declaring a non-v1 integer schema."""
    try:
        raw = json.loads(read_owned_file(root / _RECORD, maximum=_MAX_RECORD))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return False
    return isinstance(raw, dict) and type(raw.get("version")) is int and raw["version"] != 1


def _claim_for(project: Path) -> ResolvedInstallation | None:
    matches = []
    home = data_home()
    for workspace_id in installation_ids():
        # Read the atomic identity only. An unrelated installation may be busy
        # executing a task. A matching identity is rechecked under its own lock.
        try:
            root = _installation_root(home, workspace_id)
        except FileNotFoundError:
            # A peer disposal may have retired this entry since installation_ids().
            continue
        try:
            item = _load(root)
        except InstallationError:
            if not _exists(root) or _unsupported_schema_version(root):
                continue
            raise
        record = item.record
        attachment = record.active_attachment if record.setup_phase == "complete" else record.original_attachment
        if record.setup_phase != "retired" and attachment is not None and attachment.project == project:
            matches.append(item)
    if len(matches) > 1:
        raise InstallationError(f"multiple installation records for {project}, inspect the private workspace list")
    return matches[0] if matches else None


def _incomplete(record: Installation) -> InstallationError:
    return InstallationError(
        f"workspace {record.workspace_id} setup is {record.setup_phase}, "
        f"inspect it with shepherd workspace info {record.workspace_id} and repeat the original init with "
        f"--resume {record.workspace_id} for unchanged inputs"
    )


def verify_attachment(resolved: ResolvedInstallation, location: GitLocation) -> ResolvedInstallation:
    """Check both records and actual physical identity before borrowing a checkout."""
    record = resolved.record
    if record.setup_phase != "complete":
        raise _incomplete(record)
    if record.active_attachment is None or record.pending_disposal is not None or record.pending_restore is not None:
        raise InstallationError(f"workspace {record.workspace_id} is detached or has unfinished maintenance")
    ensure_no_pending_restore(location)
    if (
        read_locator(location) != record.workspace_id
        or PhysicalIdentity.observe(location.locator) != record.locator_identity
    ):
        raise InstallationError(f"lost or replaced locator for workspace {record.workspace_id}")
    _verify_store(resolved)
    return replace(resolved, attachment=record.active_attachment.verify(location))


def resolve_installation(project: Path, *, enclosing: bool = False) -> ResolvedInstallation | None:
    """Return a verified association or genuine absence. Stop at a nearer broken record."""
    location = discover_workspace(project)
    if location is None:
        return None
    ensure_no_pending_restore(location)
    candidates = location.enclosing() if enclosing else iter((location,))
    for candidate in candidates:
        check_project(candidate.project)
        workspace_id = read_locator(candidate)
        if workspace_id is None:
            if previous := _claim_for(candidate.project):
                if previous.record.setup_phase != "complete":
                    raise _incomplete(previous.record)
                prior = previous.record.active_attachment
                remedy = "Use a new unused directory."
                if (
                    prior is not None
                    and prior.worktree == candidate.worktree == candidate.project
                    and prior.git_dir == candidate.git_dir == candidate.project / ".git"
                    and not previous.record.pending_restore
                ):
                    remedy = (
                        f"Only for a verified replacement checkout, repeat init with --fresh-after {previous.workspace_id}. "
                        "Otherwise use a new unused directory."
                    )
                raise InstallationError(
                    f"workspace {previous.workspace_id} has lost its locator, inspect before reuse. {remedy}"
                )
            continue
        try:
            root = _installation_root(data_home(), workspace_id)
        except FileNotFoundError as exc:
            raise InstallationError(
                f"workspace {workspace_id} has no installation in this VCS_CORE_HOME, check the original home"
            ) from exc
        with installation_lock(root, shared=True):
            return verify_attachment(_load(root), candidate)
    return None


class Maintenance:
    """A compare-and-replace transition that expires with its owner's exclusive lock."""

    def __init__(self, installation: ResolvedInstallation) -> None:
        self.installation = installation

    def update(self, **fields: object) -> ResolvedInstallation:
        previous = self.installation
        root = previous.root
        if not holds_lock(LockRank.INSTALLATION, root) or _load(root).record != previous.record:
            raise InstallationError("stale workspace transition or missing installation ownership")
        reserved = {
            "version",
            "workspace_id",
            "store_path",
            "root_identity",
            "operation_id",
            "adoption",
            "inputs",
            "original_attachment",
        }
        if reserved.intersection(fields) or (
            previous.record.setup_phase == "complete"
            and {"setup_phase", "store_identity", "ground_world_id", "initial_checkpoint"}.intersection(fields)
        ):
            raise InstallationError("cannot change durable installation identity")
        updated = Installation.model_validate({**previous.record.model_dump(), **fields})
        data = _encode(updated)
        if len(data) > _MAX_RECORD:
            raise InstallationError("workspace metadata exceeds the bounded installation record")
        with trusted_host_file_io():
            publish_bytes(root / _RECORD, data)
        self.installation = replace(previous, record=updated)
        return self.installation


@contextmanager
def maintain_installation(workspace_id: str) -> Iterator[Maintenance]:
    """Own one existing installation for a named maintenance transition."""
    root = _installation_root(data_home(), workspace_id)
    with installation_lock(root):
        resolved = _load(root)
        if resolved.record.pending_disposal is None:
            _verify_store(resolved)
        yield Maintenance(resolved)


class Setup:
    """One preflighted claim and its one-time completion transition."""

    def __init__(
        self,
        owner: Maintenance,
        location: GitLocation,
        *,
        existing: bool,
        verify_inputs: Callable[[], str] | None = None,
    ) -> None:
        self._owner = owner
        self._location = location
        self._verify_inputs = verify_inputs
        self.existing = existing

    @property
    def installation(self) -> ResolvedInstallation:
        return self._owner.installation

    def complete(self, checkpoint: str | None) -> ResolvedInstallation:
        resolved = self.installation
        record = resolved.record
        if (
            self.existing
            or record.setup_phase != "claimed"
            or not holds_lock(LockRank.WORKTREE, self._location.git_dir)
        ):
            raise InstallationError("setup does not own an incomplete claim")
        location = discover_workspace(self._location.project)
        if (
            location is None
            or read_locator(location) != record.workspace_id
            or PhysicalIdentity.observe(location.locator) != record.locator_identity
        ):
            raise InstallationError("setup claim was lost before completion")
        ensure_no_pending_restore(location)
        record.original_attachment.verify(location)
        if self._verify_inputs is not None and self._verify_inputs() != record.inputs:
            raise InstallationError("physical inputs changed before setup completion")
        directory_info(resolved.store_path)
        read_owned_file(resolved.store_path / "identity.json", maximum=8192)
        return self._owner.update(
            setup_phase="complete",
            active_attachment=record.original_attachment,
            store_identity=PhysicalIdentity.observe(resolved.store_path),
            ground_world_id=read_ground_world_id(str(resolved.store_path)),
            initial_checkpoint=checkpoint,
        )


def _new_intent(home: Path, location: GitLocation, adoption: str | None, inputs: str) -> str:
    workspace_id = "ws-" + uuid.uuid4().hex
    parent = home / "workspaces"
    root = parent / workspace_id
    staging = parent / ("." + workspace_id)
    with trusted_host_file_io():
        absent = []
        ancestor = home
        while not _exists(ancestor):
            absent.append(ancestor)
            ancestor = ancestor.parent
        for item in reversed(absent):
            private_directory(item)
        private_directory(parent)
        staging.mkdir(mode=0o700)
        record = Installation(
            version=1,
            workspace_id=workspace_id,
            store_path=root / "store",
            root_identity=PhysicalIdentity.observe(staging),
            operation_id="setup-" + uuid.uuid4().hex,
            adoption=adoption,
            inputs=inputs,
            original_attachment=Attachment.capture(location),
        )
        publish_bytes(staging / _RECORD, _encode(record), exclusive=True)
        rename_exclusive(staging, root)
    return workspace_id


def _claim_setup(owner: Maintenance, location: GitLocation) -> None:
    record = owner.installation.record
    if record.setup_phase == "intent":
        identity = prepare_locator(location, record.workspace_id)
        record = owner.update(setup_phase="claiming", locator_identity=identity).record
    if record.setup_phase == "claiming":
        try:
            publish_locator(location, record.workspace_id, staged=record.locator_identity)
        except FileNotFoundError as exc:
            raise InstallationError(
                "cannot prove whether the setup claim was published, preserve both records"
            ) from exc
        record = owner.update(setup_phase="claimed").record
    if (
        record.setup_phase != "claimed"
        or read_locator(location) != record.workspace_id
        or PhysicalIdentity.observe(location.locator) != record.locator_identity
    ):
        raise InstallationError("cannot verify the original setup claim, preserve both records")


@contextmanager
def setup_installation(
    project: Path,
    *,
    adoption: str | None,
    inputs: str,
    resume: str | None = None,
    verify_inputs: Callable[[], str] | None = None,
) -> Iterator[Setup]:
    """Hold namespace, installation and physical ownership through verified provisioning."""
    with namespace_lock(project):
        check_project(project)
        location = discover_workspace(project)
        if location is None:
            raise InstallationError("managed workspace setup requires an initialized Git worktree")
        ensure_no_pending_restore(location)
        workspace_id = read_locator(location)
        if workspace_id is None and (prior := _claim_for(location.project)):
            workspace_id = prior.workspace_id
            if prior.record.setup_phase == "complete":
                raise InstallationError(f"prior workspace {workspace_id} lost its locator, inspect before reuse")
        if resume is not None and validate_workspace_id(resume) != workspace_id:
            raise InstallationError("cannot resume a different workspace setup")
        fresh = workspace_id is None
        if workspace_id is None:
            with worktree_lock(location.git_dir):
                if discover_workspace(project) != location or read_locator(location) is not None:
                    raise InstallationError("project changed before setup, retry discovery")
                ensure_no_pending_restore(location)
                if verify_inputs is not None and verify_inputs() != inputs:
                    raise InstallationError("project changed before setup, repeat preflight")
            workspace_id = _new_intent(data_home(), location, adoption, inputs)
        try:
            root = _installation_root(data_home(), workspace_id)
        except FileNotFoundError as exc:
            raise InstallationError(
                f"workspace {workspace_id} belongs to a different or unavailable VCS_CORE_HOME"
            ) from exc
        with installation_lock(root), worktree_lock(location.git_dir):
            current = discover_workspace(project)
            if current != location:
                raise InstallationError("Git administration changed during setup")
            ensure_no_pending_restore(current)
            resolved = _load(root)
            record = resolved.record
            if record.setup_phase == "complete":
                yield Setup(Maintenance(verify_attachment(resolved, current)), current, existing=True)
                return
            if not fresh and (resume is None or record.setup_phase == "retired"):
                raise _incomplete(record)
            if record.adoption != adoption or record.inputs != inputs:
                raise InstallationError(f"inputs or adoption mode changed for incomplete workspace {workspace_id}")
            if verify_inputs is not None and verify_inputs() != inputs:
                raise InstallationError(f"physical inputs changed before setup claim for {workspace_id}")
            verified = record.original_attachment.verify(current)
            owner = Maintenance(replace(resolved, attachment=verified))
            _claim_setup(owner, current)
            yield Setup(owner, current, existing=False, verify_inputs=verify_inputs)


def retire_setup(workspace_id: str) -> ResolvedInstallation:
    """Retire an interrupted setup without erasing the partial store or another claim."""
    prior = open_installation(workspace_id)
    original = prior.record.original_attachment
    with namespace_lock(original.project), maintain_installation(workspace_id) as owner:
        record = owner.installation.record
        if record.setup_phase == "complete":
            raise InstallationError("completed workspace setup cannot be retired")
        location = discover_workspace(original.project)
        if location is None:
            raise InstallationError("original worktree is unavailable, preserve the incomplete installation")
        original.verify(location)
        with worktree_lock(location.git_dir):
            current = read_locator(location)
            if current == workspace_id:
                if PhysicalIdentity.observe(location.locator) != record.locator_identity:
                    raise InstallationError("setup locator was replaced")
            elif record.setup_phase == "claimed":
                raise InstallationError("lost setup claim, cannot verify ownership")
            elif record.setup_phase == "claiming":
                staged = location.locator.with_name(".claim-" + workspace_id)
                if not _exists(staged) or PhysicalIdentity.observe(staged) != record.locator_identity:
                    raise InstallationError("setup publication uncertain, preserve the original installation")
            if record.setup_phase != "retired":
                owner.update(setup_phase="retired")
            if current == workspace_id:
                release_locator(location, workspace_id)
            return owner.installation
