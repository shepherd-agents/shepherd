"""Physical identities and the per-worktree, per-prefix workspace claim."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from commons_vcs.workspace import validate_workspace_id
from pydantic import BaseModel, ConfigDict, Field

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._host_locks import LockRank, holds_lock
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._posix_primitives import (
    canonical_directory,
    directory_info,
    private_directory,
    publish_bytes,
    read_owned_file,
    rename_exclusive,
    sync_directory,
)
from vcs_core._regular_file import alias_key

if TYPE_CHECKING:
    from collections.abc import Iterator


class InstallationError(InvalidRepositoryStateError):
    """Discovery or association evidence is absent, unsafe or inconsistent."""


class PhysicalIdentity(BaseModel):
    """An observed filesystem object. Continuity also requires agreement of both records."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    device: int
    inode: int
    created: int | None

    @classmethod
    def observe(cls, path: Path) -> PhysicalIdentity:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise InstallationError(f"refusing linked workspace metadata at {path}")
        birth = getattr(info, "st_birthtime", None)
        return cls(
            device=info.st_dev,
            inode=info.st_ino,
            created=int(birth * 1_000_000) if birth is not None else None,
        )


@dataclass(frozen=True)
class GitLocation:
    """Physical paths determine the locator. Git spelling is for Git queries only."""

    project: Path
    worktree: Path
    git_dir: Path
    common_dir: Path
    git_prefix: str

    @property
    def prefix(self) -> str:
        return "/".join(self.project.relative_to(self.worktree).parts)

    @property
    def locator(self) -> Path:
        digest = hashlib.sha256(os.fsencode(self.prefix)).hexdigest()
        return self.git_dir / "vcs-core" / "projects" / digest

    def enclosing(self) -> Iterator[GitLocation]:
        """Walk this worktree only, nearest first."""
        yield self
        path = self.project
        prefix = self.git_prefix
        while path != self.worktree:
            path = path.parent
            prefix = prefix.rpartition("/")[0]
            yield GitLocation(path, self.worktree, self.git_dir, self.common_dir, prefix)


class Attachment(BaseModel):
    """Durable observation of a single candidate or active checkout."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    attachment_id: str = Field(pattern=r"^att-[0-9a-f]{32}$")
    project: Path
    worktree: Path
    git_dir: Path
    common_dir: Path
    prefix: str
    project_identity: PhysicalIdentity
    worktree_identity: PhysicalIdentity
    git_identity: PhysicalIdentity
    common_identity: PhysicalIdentity
    parent_identity: PhysicalIdentity

    @classmethod
    def capture(cls, location: GitLocation, *, attachment_id: str | None = None) -> Attachment:
        return cls(
            attachment_id=attachment_id if attachment_id is not None else "att-" + uuid.uuid4().hex,
            project=location.project,
            worktree=location.worktree,
            git_dir=location.git_dir,
            common_dir=location.common_dir,
            prefix=location.prefix,
            project_identity=PhysicalIdentity.observe(location.project),
            worktree_identity=PhysicalIdentity.observe(location.worktree),
            git_identity=PhysicalIdentity.observe(location.git_dir),
            common_identity=PhysicalIdentity.observe(location.common_dir),
            parent_identity=PhysicalIdentity.observe(location.project.parent),
        )

    def verify(self, location: GitLocation) -> VerifiedAttachment:
        if self != Attachment.capture(location, attachment_id=self.attachment_id):
            raise InstallationError(f"workspace {self.attachment_id} moved or was replaced, preserve both checkouts")
        return VerifiedAttachment(**self.model_dump())


class VerifiedAttachment(Attachment):
    """An observation rechecked against the physical checkout in this operation."""


_GIT_OVERRIDE = {
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
}


def _marker_root(project: Path) -> Path | None:
    for path in (project, *project.parents):
        try:
            info = (path / ".git").lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)) or info.st_uid != os.getuid():
            raise InstallationError(f"unsafe Git administration at {path / '.git'}")
        return path
    return None


def _validate_administration(root: Path, administrative: Path, common: Path) -> None:
    for path in (root, administrative, common):
        directory_info(path)
    marker = root / ".git"
    if administrative == common:
        if marker != administrative:
            raise InstallationError(f"unsupported separate Git administration for {root}")
    else:
        if (
            not stat.S_ISREG(marker.lstat().st_mode)
            or common.name != ".git"
            or administrative.parent != common / "worktrees"
        ):
            raise InstallationError(f"unverified linked worktree administration for {root}")
        link = read_owned_file(administrative / "gitdir", maximum=4096).removesuffix(b"\n")
        back = administrative / os.fsdecode(link)
        if not os.path.samestat(back.lstat(), marker.lstat()):
            raise InstallationError(f"linked worktree does not own Git administration for {root}")
    if administrative.is_relative_to(root) and administrative != marker:
        raise InstallationError(f"Git administration exposed inside checkout at {administrative}")


def discover_workspace(project: Path) -> GitLocation | None:
    """Distinguish real Git absence from a failed command or conflicting environment."""
    if overrides := _GIT_OVERRIDE.intersection(os.environ):
        raise InstallationError(f"clear conflicting Git workspace overrides: {', '.join(sorted(overrides))}")
    project = canonical_directory(project)
    marker = _marker_root(project)
    result = subprocess.run(
        [
            "git",
            "-C",
            str(project),
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
            "--show-prefix",
            "--is-inside-work-tree",
        ],
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"},
    )
    if result.returncode:
        if marker is None and result.returncode == 128 and result.stderr.startswith(b"fatal: not a git repository"):
            return None
        raise InstallationError(f"cannot verify Git worktree at {project}, check Git administration")
    lines = result.stdout.removesuffix(b"\n").split(b"\n")
    if len(lines) != 5 or lines[-1] != b"true":
        raise InstallationError(f"ambiguous Git workspace at {project}")
    root, admin, common = (canonical_directory(Path(os.fsdecode(value))) for value in lines[:3])
    prefix = os.fsdecode(lines[3]).removesuffix("/")
    if root != marker or not project.is_relative_to(root) or (prefix and canonical_directory(root / prefix) != project):
        raise InstallationError(f"Git worktree or prefix disagrees with checkout at {project}")
    if not prefix and project != root:
        raise InstallationError(f"Git did not identify a prefix for {project}")
    _validate_administration(root, admin, common)
    directory_info(project)
    return GitLocation(project, root, admin, common, prefix)


def _raise_walk_error(error: OSError) -> None:
    raise error


def verify_no_embedded_workspace(project: Path) -> None:
    """Preflight an uninitialized root before even creating a Git repository."""
    if any(alias_key(part).startswith(".vcs-core-restore-") for part in project.parts):
        raise InstallationError(f"workspace restore staging path is reserved: {project}")
    for current, directories, files in os.walk(project, onerror=_raise_walk_error, followlinks=False):
        for name in (*directories, *files):
            key = alias_key(name)
            if key in {".git", ".vcscore"} or key.startswith(".vcs-core-restore-"):
                raise InstallationError(f"embedded workspace or pending restore at {Path(current) / name}")


def ensure_no_pending_restore(location: GitLocation) -> None:
    """Treat even a malformed reservation as a blocker for every project prefix."""
    control = location.git_dir / "vcs-core"
    try:
        directory_info(control, private=True)
        (control / "pending-restore").lstat()
    except FileNotFoundError:
        return
    raise InstallationError(f"incomplete workspace restore at {location.worktree}, inspect the original workspace")


def _locator_bytes(workspace_id: str) -> bytes:
    return (validate_workspace_id(workspace_id) + "\n").encode("ascii")


def read_locator(location: GitLocation) -> str | None:
    """Read only complete, canonical IDs from verified administrative directories."""
    locator = location.locator
    try:
        directory_info(locator.parent.parent, private=True)
        directory_info(locator.parent, private=True)
        raw = read_owned_file(locator, maximum=36)
    except FileNotFoundError:
        return None
    try:
        workspace_id = validate_workspace_id(raw.decode("ascii").removesuffix("\n"))
        if raw == _locator_bytes(workspace_id):
            return workspace_id
    except ValueError:
        pass
    raise InstallationError(f"incomplete or invalid workspace locator at {locator}, preserve the claim")


def _require_owner(location: GitLocation) -> None:
    if not holds_lock(LockRank.WORKTREE, location.git_dir):
        raise InstallationError("workspace locator changes require physical worktree ownership")


def prepare_locator(location: GitLocation, workspace_id: str) -> PhysicalIdentity:
    """Stage a complete opaque claim before granting permission to publish it."""
    _require_owner(location)
    payload = _locator_bytes(workspace_id)
    parent = location.locator.parent
    staged = parent / (".claim-" + workspace_id)
    with trusted_host_file_io():
        private_directory(parent)
        try:
            existing = read_owned_file(staged, maximum=36)
        except FileNotFoundError:
            publish_bytes(staged, payload, exclusive=True)
        else:
            if payload != existing:
                raise InstallationError("invalid staged workspace claim, preserve existing evidence")
        sync_directory(parent)
        return PhysicalIdentity.observe(staged)


def publish_locator(location: GitLocation, workspace_id: str, *, staged: PhysicalIdentity | None = None) -> None:
    """Publish without replacement and verify a matching retry after a lost reply."""
    _require_owner(location)
    payload = _locator_bytes(workspace_id)
    locator = location.locator
    if (existing := read_locator(location)) is not None:
        if existing != workspace_id or (staged is not None and PhysicalIdentity.observe(locator) != staged):
            raise InstallationError(f"conflicting workspace claim for {existing}, preserving its locator")
        sync_directory(locator.parent)
        return
    if staged is None:
        staged = prepare_locator(location, workspace_id)
    source = locator.with_name(".claim-" + workspace_id)
    with trusted_host_file_io():
        if PhysicalIdentity.observe(source) != staged or read_owned_file(source, maximum=36) != payload:
            raise InstallationError("staged workspace claim changed, refusing publication")
        rename_exclusive(source, locator)
    if read_locator(location) != workspace_id or PhysicalIdentity.observe(locator) != staged:
        raise InstallationError("cannot verify workspace claim after publication")


def release_locator(location: GitLocation, workspace_id: str) -> None:
    """Remove a confirmed matching locator only under the original physical lock."""
    _require_owner(location)
    validate_workspace_id(workspace_id)
    if read_locator(location) != workspace_id:
        raise InstallationError("workspace claim does not match, refusing removal")
    with trusted_host_file_io():
        location.locator.unlink()
        sync_directory(location.locator.parent)
