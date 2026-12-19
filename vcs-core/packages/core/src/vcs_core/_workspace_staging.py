"""Private evidence for one file effect within an existing materialization run.

A staged replacement retains the inode of the temporary until its atomic
rename. Losing that inode from the temporary name can mean the target was
already replaced. Old destination bytes alone never authorize another write.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core import _physical_files as physical
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._posix_primitives import publish_bytes, read_owned_file

if TYPE_CHECKING:
    from vcs_core._physical_files import ExactPhysicalState


class UncertainFileAttemptError(InvalidRepositoryStateError):
    """A previous write or the evidence for it cannot be ruled out safely."""


@dataclass(frozen=True)
class FileAttempt:
    unit: str
    path: str
    phase: str
    temporary: str | None
    previous: tuple[int, ...] | None
    staging: tuple[int, int] | None = None


@dataclass(frozen=True)
class Staging:
    """Attempt data is private to one frozen unit under its existing run directory."""

    directory: Path | None
    unit: str
    required: bool = False

    def _record(self, path: str) -> Path:
        assert self.directory is not None
        return self.directory / ("file-" + hashlib.sha256(path.encode()).hexdigest() + ".json")

    def persist(self, attempt: FileAttempt) -> None:
        if self.directory is not None:
            publish_bytes(self._record(attempt.path), json.dumps(asdict(attempt), sort_keys=True).encode())

    def read(self, path: str) -> FileAttempt | None:
        if self.directory is None:
            return None
        try:
            raw = json.loads(read_owned_file(self._record(path), maximum=32768))
            if not isinstance(raw, dict):
                raise TypeError
            for key, size in (("previous", 7), ("staging", 2)):
                values = raw[key]
                if values is not None:
                    if not isinstance(values, list) or len(values) != size or not all(type(i) is int for i in values):
                        raise ValueError
                    raw[key] = tuple(values)
            attempt = FileAttempt(**raw)
            temporary = attempt.temporary
            if (
                attempt.unit != self.unit
                or attempt.path != path
                or attempt.phase not in {"prepared", "intent", "staged", "ready", "complete"}
                or (attempt.staging is not None and temporary is None)
                or (attempt.phase == "prepared" and temporary is not None)
                or (attempt.phase == "intent" and attempt.staging is not None)
                or (attempt.phase == "staged" and attempt.staging is None)
                or (attempt.phase in {"ready", "complete"} and temporary is not None and attempt.staging is None)
                or (
                    temporary is not None
                    and (
                        not temporary.startswith(physical.TEMPORARY)
                        or uuid.UUID(hex=temporary.removeprefix(physical.TEMPORARY)).hex
                        != temporary.removeprefix(physical.TEMPORARY)
                    )
                )
            ):
                raise ValueError
            return attempt
        except FileNotFoundError as exc:
            if self.required:
                raise UncertainFileAttemptError(
                    f"Missing file-attempt evidence for {path!r}. Preserve the original materialization run."
                ) from exc
            return None
        except (TypeError, ValueError, KeyError, AttributeError, OSError) as exc:
            raise UncertainFileAttemptError(f"Invalid file-attempt evidence for {path!r}. Preserve the run.") from exc

    def check(
        self,
        workspace: Path,
        path: str,
        *,
        observed: ExactPhysicalState,
        matched: bool,
        data: bytes | None,
        mode: int | None,
    ) -> Path | None:
        """Inspect the original attempt without resuming or removing any staged object."""
        attempt = self.read(path)
        if attempt is None or attempt.phase == "prepared":
            return None
        staged = None
        if attempt.temporary is not None:
            if data is None:
                raise InvalidRepositoryStateError(f"Unexpected staging evidence for deletion of {path!r}.")
            relative = Path(path).with_name(attempt.temporary)
            candidate = physical.observe(workspace, relative.as_posix())
            if candidate.kind != "absent":
                if (
                    candidate.kind != "file"
                    or candidate.identity is None
                    or candidate.identity[:2] != attempt.staging
                    or candidate.content is None
                    or not data.startswith(candidate.content)
                    or candidate.permissions not in (0o600, mode)
                    or (attempt.phase == "ready" and (candidate.content != data or candidate.permissions != mode))
                    or attempt.phase not in {"staged", "ready"}
                ):
                    raise UncertainFileAttemptError(
                        f"Cannot verify owned staging file {relative!s} for {path!r}. Preserve the occupant and run."
                    )
                staged = workspace / relative
        if matched:
            if staged is not None:
                raise InvalidRepositoryStateError(
                    f"Unresolved staging for already matching {path!r}. Preserve both files."
                )
            return None
        if (
            attempt.phase == "complete"
            or observed.identity != attempt.previous
            or (attempt.phase == "ready" and data is not None and staged is None)
        ):
            raise UncertainFileAttemptError(
                f"Refusing to repeat a possible completed write to {path!r}. "
                "Preserve the later edit and restore the exact reviewed target before verifying."
            )
        return staged

    def write(self, root: Path, before: ExactPhysicalState, data: bytes | None, mode: int | None) -> None:
        """Pin parent and entry, stage privately and sync before publication."""
        path = before.path
        with physical.parent_directory(root, path, create=data is not None) as (parent, leaf):
            if physical.observe_leaf(parent, leaf, path) != before:
                raise InvalidRepositoryStateError(f"Physical file {path!r} changed after preflight.")
            previous = self.read(path)
            if previous is not None and previous.temporary is not None:
                owned = self.check(root, path, observed=before, matched=False, data=data, mode=mode)
                if owned is not None:
                    if previous.phase == "ready":
                        # A ready, synced file is the proof replacement has not
                        # occurred yet. Keep that proof until the atomic move.
                        self._publish(parent, leaf, previous, before, data, mode)
                        return
                    self._unlink_stage(parent, previous)
            temporary = physical.TEMPORARY + uuid.uuid4().hex if data is not None else None
            attempt = FileAttempt(self.unit, path, "intent", temporary, before.identity)
            self.persist(attempt)
            if data is None:
                self.persist(replace(attempt, phase="ready"))
                if physical.observe_leaf(parent, leaf, path) != before:
                    raise InvalidRepositoryStateError(f"Physical file {path!r} changed before deletion.")
                os.unlink(leaf, dir_fd=parent)
                os.fsync(parent)
                self.persist(replace(attempt, phase="complete"))
            else:
                assert temporary is not None
                assert mode is not None
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(temporary, flags, 0o600, dir_fd=parent)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        info = os.fstat(fd)
                        attempt = replace(attempt, phase="staged", staging=(info.st_dev, info.st_ino))
                        self.persist(attempt)
                        stream.write(data)
                        stream.flush()
                        os.fchmod(fd, mode)
                        os.fsync(fd)
                    os.fsync(parent)
                    attempt = replace(attempt, phase="ready")
                    self.persist(attempt)
                    self._publish(parent, leaf, attempt, before, data, mode)
                except BaseException:
                    if self.directory is None and attempt.staging is not None:
                        with suppress(FileNotFoundError):
                            self._unlink_stage(parent, attempt)
                    raise
        if data is None:
            _remove_empty_ancestors(root, path)

    def _publish(
        self,
        parent: int,
        leaf: str,
        attempt: FileAttempt,
        before: ExactPhysicalState,
        data: bytes | None,
        mode: int | None,
    ) -> None:
        path = before.path
        temporary = attempt.temporary
        assert temporary is not None
        candidate = physical.observe_leaf(parent, temporary, path)
        if (
            candidate.identity is None
            or candidate.identity[:2] != attempt.staging
            or candidate.content != data
            or candidate.permissions != mode
            or physical.observe_leaf(parent, leaf, path) != before
        ):
            raise InvalidRepositoryStateError(f"Staging or destination changed before replacement of {path!r}.")
        os.replace(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
        self.persist(replace(attempt, phase="complete"))

    @staticmethod
    def _unlink_stage(parent: int, attempt: FileAttempt) -> None:
        assert attempt.temporary is not None
        info = os.stat(attempt.temporary, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != attempt.staging:
            raise InvalidRepositoryStateError(f"Staging identity changed for {attempt.path!r}.")
        os.unlink(attempt.temporary, dir_fd=parent)
        os.fsync(parent)


def _remove_empty_ancestors(root: Path, path: str) -> None:
    parts = path.split("/")[:-1]
    while parts:
        try:
            with physical.parent_directory(root, "/".join(parts)) as (parent, leaf):
                os.rmdir(leaf, dir_fd=parent)
                os.fsync(parent)
        except OSError:
            return
        parts.pop()
