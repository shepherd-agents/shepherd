"""Rebuildable, per-user runtime bytes with generation-bound checks and a live lease.

Verification contract (decision D6 of the native-lane cost plan):

- Backing Git. Every acquisition re-reads the cited manifest and compares its canonical
  bytes. A cache hit consumes the cached tree, not Git objects, so the entry walk is
  verify-only and uses the store instance's content verdicts. Building or repairing a
  tree is a byte-consuming read and never consults a verdict.
- Cached tree. A tree is built from verified bytes and then made owner-read-only. Its
  marker binds the root's identity to a digest of every entry's type, mode, size, inode,
  modification time and change time. Each acquisition compares that digest. Each
  process's first acquisition of a generation, and any mismatch, hashes the whole tree.
  A content difference is quarantined and rebuilt; matching content with changed
  metadata is primed again and re-recorded. A child made by ``fork()`` is a new process:
  it inherits no record of what its parent hashed. A lease's post-acquisition check follows
  the same rule: a stat mismatch hashes the tree, and only a content difference refuses.
- Each generation is its own tree. Generations share no inodes, so nothing a cache
  operation does to one generation changes another's metadata. (Cross-generation
  hard-link reuse was measured on 2026-09-27 at about one second per new generation and
  removed.)

This is a same-user host integrity check, not an enforcement guarantee. The native
jail denies task writes to the tree. An ordinary process cannot reset a change time, so
any ordinary modification changes the digest; content altered without a metadata change
(media faults, root) is found by the next process's first acquisition or a rebuild.

Three lifetimes meet here, each with its own owner. Artifact retention, the authoritative
image in its exact store and revision, belongs to selected-snapshot pins and preparation
custody. Materialization retention, one filesystem generation while a consumer uses it,
belongs to the shared-runtime lease below. Verification knowledge, completed checks reusable
within their permitted scope, belongs to the store-instance verdicts and the process-local
``_VERIFIED`` record. A lease does not keep Git history alive, a verdict does not keep a
directory alive, and a stored-image citation does not establish that the cached tree is
intact; the launch paths compose all three and share bytes without sharing authority.

Locks and outcomes. Holders take a shared lock; building, quarantining and evicting take
exclusive ones. Under the shared lock an acquisition observes one of four states
(:class:`_Seen`) and responds to it:

- ``CURRENT``: the marker names this generation, its stat digest matches and this process has
  hashed the content, or does so now. Lease it.
- ``UNPRIMED``: no marker names this generation (absent, interrupted build or eviction,
  another image). Take the exclusive lock and let repair establish the content state and
  prime it; absence is never treated as known corruption.
- ``DRIFTED``: the marker's stat digest differs but the full hash matches the manifest.
  Prime again and re-record under the shared lock, so live holders never block it (the
  precondition of decision D9): eviction needs the exclusive lock, priming only reads, the
  marker write is atomic, and the content is hashed once more after priming.
- ``CORRUPT``: the content differs from the manifest. Take the exclusive lock, quarantine
  and rebuild. The marker that vouched for that tree is remembered and never taken as a
  hint below.

A process waiting for the exclusive lock also checks, without a lock and every quarter
second, whether another process has meanwhile finished the generation; it then takes the
shared lock and observes again. Waiting only for the exclusive lock would queue it behind
every live holder of a generation that is already usable. Only a marker whose recorded
digest the waiter found to vouch for wrong content is refused as a hint; an intact tree
that merely lacked its marker is taken as soon as another process primes it.

Wait budget. An acquisition gives up after waiting ``VCS_CORE_SHARED_RUNTIME_WAIT_SECONDS``
(default 30, at most 300) for locks. Verified work the acquisition does itself, hashing,
building and priming, is not waiting and extends its deadline, so a builder is never timed
out by its own build (D9 clarification, 2026-09-25). The budget is a canary, not a promise: a
timeout names what it waited for, so a stalled build, a hung holder or a saturated host is
reported rather than absorbed.

Cancellation. The caller's token is checked while waiting for a lock and between the costly
phases of a build or re-priming: every few hundred materialized entries, after the built tree is
verified and before priming. An interrupted build leaves no staging directory and no primed
marker, so the next acquisition repairs it. The fixed primer keeps its own subprocess timeout.
"""

from __future__ import annotations

import enum
import fcntl
import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from vcs_core._host_cache import owned_cache_directory
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._preparation_image import image_inventory
from vcs_core._runtime_lease_cleanup import RuntimeLockCleanup
from vcs_core._stored_file_image import read_image_entries, read_manifest, verify_image_entries

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from vcs_core._file_image import FileImageManifest
    from vcs_core._image_request import StoredFileImage
    from vcs_core._world_storage_manager import WorldStorageManager


_POLICY = "vcs_core.shared_runtime.v2"
# Most recently used generations kept after a new one is built, including the new one.
KEEP_GENERATIONS = 4
#: Environment override for the acquisition wait budget in seconds; the one configurable home.
WAIT_SECONDS_ENV = "VCS_CORE_SHARED_RUNTIME_WAIT_SECONDS"
DEFAULT_WAIT_SECONDS = 30.0
MAX_WAIT_SECONDS = 300.0
_HEX = frozenset("0123456789abcdef")
_STATS_SCHEMA = b"vcs_core.shared_runtime.stats.v1\0"
_WRITE_BITS = 0o222
_REPAIR_ATTEMPTS = 3
# A waiter for the exclusive lock checks this often, without a lock, whether the generation is done.
_PEEK_SECONDS = 0.25
# Materialized entries between cancellation checks.
_CANCEL_BATCH = 256
# Generations whose full content this process hashed: (key, root device, root inode, stat digest).
_VERIFIED: set[tuple[str, int, int, str]] = set()
_VERIFIED_LOCK = threading.Lock()


def _forget_after_fork() -> None:
    """A forked child hashes each generation on its first acquisition, as any new process does (D6)."""
    global _VERIFIED, _VERIFIED_LOCK
    _VERIFIED = set()
    _VERIFIED_LOCK = threading.Lock()


os.register_at_fork(after_in_child=_forget_after_fork)


class _Seen(enum.Enum):
    """What one acquisition found under the shared lock; the module docstring has the responses."""

    CURRENT = "current"
    UNPRIMED = "unprimed"
    DRIFTED = "drifted"
    CORRUPT = "corrupt"


@dataclass(frozen=True)
class _Observation:
    seen: _Seen
    #: The verified stat digest when ``CURRENT``.
    stats: str | None = None
    #: The stat digest a present marker vouched for when the content proved ``CORRUPT``.
    vouched: str | None = None


@dataclass(frozen=True)
class SharedRuntimeLease:
    root: Path
    lock_fd: int
    stat_digest: str
    manifest: FileImageManifest
    lock_path: Path


def check_runtime_unchanged(lease: SharedRuntimeLease) -> None:
    """Refuse a leased tree whose content changed since it was acquired.

    Under D6 a stat mismatch is not itself a refusal: the tree is hashed in full and only a
    content difference refuses.
    """
    try:
        observed = _stat_digest(lease.root)
    except (OSError, ValueError) as exc:
        raise ValueError("shared runtime changed after lease issuance") from exc
    if observed != lease.stat_digest and not _matches(lease.root, lease.manifest):
        raise ValueError("shared runtime changed after lease issuance")


def shared_runtime_wait_seconds() -> float:
    """The acquisition wait budget: ``VCS_CORE_SHARED_RUNTIME_WAIT_SECONDS``, else 30 seconds."""
    raw = os.environ.get(WAIT_SECONDS_ENV)
    if not raw:
        return DEFAULT_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not 0 < value <= MAX_WAIT_SECONDS:
        raise ValueError(f"{WAIT_SECONDS_ENV} must be a number of seconds between zero and {MAX_WAIT_SECONDS:.0f}")
    return value


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError("shared runtime acquisition cancelled")


def _timed_out(mode: int, started: float, describe: Callable[[], str] | None) -> TimeoutError:
    waited = time.monotonic() - started
    wanted = "an exclusive" if mode == fcntl.LOCK_EX else "a shared"
    detail = "" if describe is None else " " + describe()
    return TimeoutError(
        f"shared runtime acquisition timed out after {waited:.1f}s waiting for {wanted} lock;{detail}"
        f" raise {WAIT_SECONDS_ENV} only after the cause is understood"
    )


class _WaitBudget:
    """One acquisition's lock-wait deadline. Verified work the acquisition does itself extends it (D9)."""

    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    @contextmanager
    def working(self) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self.deadline += time.monotonic() - started


def _lock_until(
    fd: int,
    mode: int,
    deadline: float,
    cancelled: Callable[[], bool] | None,
    describe: Callable[[], str] | None = None,
) -> None:
    started = time.monotonic()
    while True:
        _check_cancelled(cancelled)
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise _timed_out(mode, started, describe) from None
            time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))


def _wait_description(directory: Path, key: str) -> str:
    """Say what a waiting acquisition is most likely behind, for the timeout canary."""
    root, marker = directory / key, directory / (key + ".primed.json")
    # A builder may remove its staging directory between listing and stat; skip it rather than
    # let the description raise and replace the timeout it explains.
    started: list[float] = []
    for build in directory.glob(key + ".build.*"):
        with suppress(OSError):
            started.append(build.stat().st_mtime)
    if started:
        age = time.time() - max(started)
        return f"generation {key[:12]} is being built by another process (staging directory {age:.0f}s old)"
    if root.is_dir() and marker.is_file():
        return f"generation {key[:12]} is primed and held by live launches that block its repair"
    if root.is_dir():
        return f"generation {key[:12]} exists without a primed marker; another process may be priming or repairing it"
    return f"generation {key[:12]} does not exist yet; another process may be about to build it"


def _cache_directory() -> Path:
    """The per-user generation directory under the host cache home (``VCS_CORE_CACHE_HOME`` overrides)."""
    return owned_cache_directory("vcs-core", "shared-runtime")


def _lock_file(path: Path) -> int:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        os.close(fd)
        raise PermissionError("shared runtime lock has unsafe ownership or mode")
    return fd


def _expected(manifest: FileImageManifest) -> dict[str, dict[str, object]]:
    """The manifest as the cache stores it: identical except that no entry is writable."""
    expected: dict[str, dict[str, object]] = {}
    for entry in manifest.entries():
        fields = {key: value for key, value in entry.items() if key != "path"}
        fields["mode"] = entry["mode"] & ~_WRITE_BITS
        expected[entry["path"]] = fields
    return expected


def _matches(root: Path, manifest: FileImageManifest) -> bool:
    """Hash the whole tree and compare it with the read-only form of the manifest."""
    if root.is_symlink() or not root.is_dir():
        return False
    try:
        with trusted_host_file_io():
            return image_inventory(root) == _expected(manifest)
    except (OSError, ValueError):
        return False


def _stat_digest(root: Path) -> str:
    """Digest each entry's type, mode, size, device, inode and times without reading content."""
    rows: list[tuple[str, int, int, int, int, int, int]] = []
    with trusted_host_file_io():
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("shared runtime root is not a directory")
        rows.append((".", info.st_mode, info.st_size, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
        pending = [(str(root), "")]
        while pending:
            directory, prefix = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    relative = prefix + entry.name
                    if stat.S_ISDIR(info.st_mode):
                        pending.append((entry.path, relative + "/"))
                    elif not stat.S_ISREG(info.st_mode):
                        raise ValueError("shared runtime contains only directories and regular files")
                    rows.append(
                        (
                            relative,
                            info.st_mode,
                            info.st_size,
                            info.st_dev,
                            info.st_ino,
                            info.st_mtime_ns,
                            info.st_ctime_ns,
                        )
                    )
    digest = hashlib.sha256(_STATS_SCHEMA)
    for row in sorted(rows):
        digest.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
    return digest.hexdigest()


def _freeze(root: Path) -> None:
    """Remove every write bit, deepest entries first, so host code cannot alter the tree.

    Linux has no ``lchmod``; each entry's type is checked without following links first.
    """
    with trusted_host_file_io():
        for directory, _subdirectories, files in os.walk(root, topdown=False):
            for path in (*(Path(directory, name) for name in files), Path(directory)):
                info = path.lstat()
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    raise ValueError("shared runtime contains only directories and regular files")
                mode = stat.S_IMODE(info.st_mode)
                if mode & _WRITE_BITS:
                    path.chmod(mode & ~_WRITE_BITS)


def _remove(path: Path) -> None:
    """Remove a cache path, restoring owner write on directories of a read-only tree first."""
    with trusted_host_file_io():
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
            return
        # os.walk yields only real directories; it never descends through a link.
        for directory, _subdirectories, _files in os.walk(path):
            Path(directory).chmod(0o700)
        shutil.rmtree(path)


def _marker_record(marker: Path, root: Path) -> tuple[str, str] | None:
    """Return a well-formed marker's (image digest, stat digest) when it binds this exact root."""
    try:
        info = marker.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            return None
        value = json.loads(marker.read_bytes())
        root_info = root.lstat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISDIR(root_info.st_mode) or type(value) is not dict:
        return None
    if set(value) != {"schema", "digest", "device", "inode", "stats"}:
        return None
    if (value["schema"], value["device"], value["inode"]) != (_POLICY, root_info.st_dev, root_info.st_ino):
        return None
    digest, stats = value["digest"], value["stats"]
    if type(digest) is not str or type(stats) is not str or len(stats) != 64:
        return None
    return digest, stats


def _read_marker(marker: Path, root: Path, manifest: FileImageManifest) -> str | None:
    """Return the recorded stat digest when the marker names this exact generation."""
    record = _marker_record(marker, root)
    return record[1] if record is not None and record[0] == manifest.ref.digest else None


def _write_record(marker: Path, root: Path, digest: str, stats: str) -> None:
    info = root.lstat()
    temporary = marker.with_name(marker.name + "." + uuid.uuid4().hex)
    try:
        temporary.write_text(
            json.dumps(
                {"schema": _POLICY, "digest": digest, "device": info.st_dev, "inode": info.st_ino, "stats": stats},
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        temporary.chmod(0o600)
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)


def _write_marker(marker: Path, root: Path, manifest: FileImageManifest, stats: str) -> None:
    _write_record(marker, root, manifest.ref.digest, stats)


def _materialize(
    manager: WorldStorageManager,
    image: StoredFileImage,
    manifest: FileImageManifest,
    staging: Path,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    """Write every verified Git entry into ``staging``."""
    with trusted_host_file_io():
        for index, (entry, raw) in enumerate(read_image_entries(manager, image, manifest)):
            if index % _CANCEL_BATCH == 0:
                _check_cancelled(cancelled)
            if entry["path"] == ".":
                continue
            path = staging / entry["path"]
            if entry["kind"] == "directory":
                path.mkdir(mode=0o755)
                path.chmod(0o755)
                continue
            assert raw is not None
            with path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fchmod(stream.fileno(), entry["mode"])
                os.fsync(stream.fileno())


def _record_use(lock: int) -> None:
    """Stamp the generation's lock file; its modification time orders eviction."""
    with suppress(OSError):
        os.utime(lock)


def _generation_paths(directory: Path, key: str) -> list[Path]:
    return [
        directory / key,
        directory / (key + ".primed.json"),
        *directory.glob(key + ".build.*"),
        *directory.glob(key + ".quarantine.*"),
    ]


def evict_idle_generations(directory: Path, *, keep: int, current: str) -> list[str]:
    """Remove least recently used generations beyond ``keep`` that no process holds.

    Each candidate is taken with a non-blocking exclusive lock and skipped when any
    holder or repairer has it. The marker goes first, so an interrupted eviction leaves
    an unprimed generation that the next acquisition repairs or a later pass removes.
    Lock files stay: a waiter may already hold a descriptor for one.
    """
    if type(keep) is not int or keep < 1:
        raise ValueError("eviction must keep at least the current generation")
    candidates: list[tuple[int, str]] = []
    for lock_path in directory.glob("*.lock"):
        key = lock_path.name[: -len(".lock")]
        if key == current or len(key) != 64 or not set(key) <= _HEX:
            continue
        if not any(path.exists() or path.is_symlink() for path in _generation_paths(directory, key)):
            continue
        with suppress(OSError):
            candidates.append((lock_path.stat().st_mtime_ns, key))
    candidates.sort(reverse=True)
    evicted: list[str] = []
    for _used, key in candidates[keep - 1 :]:
        try:
            fd = _lock_file(directory / (key + ".lock"))
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            (directory / (key + ".primed.json")).unlink(missing_ok=True)
            for path in _generation_paths(directory, key):
                _remove(path)
            evicted.append(key)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return evicted


def _token(key: str, root: Path, stats: str) -> tuple[str, int, int, str]:
    info = root.lstat()
    return key, info.st_dev, info.st_ino, stats


def _verify_backing(manager: WorldStorageManager, image: StoredFileImage, manifest: FileImageManifest) -> None:
    actual = read_manifest(manager, image)
    if actual.canonical_bytes != manifest.canonical_bytes:
        raise ValueError("shared runtime backing manifest changed")
    # Verify-only under D6: a hit executes the cached tree. A rebuild re-reads every object.
    verify_image_entries(manager, image, manifest)


def _observe(key: str, root: Path, marker: Path, manifest: FileImageManifest) -> _Observation:
    """Classify the generation under the shared lock; see :class:`_Seen` and the module docstring.

    A stat digest that matches the marker and that this process has already hashed is current
    without another hash. Any other readable state is hashed now, as D6 requires, so the
    caller learns whether the content is intact before it decides how to repair.
    """
    recorded = _read_marker(marker, root, manifest)
    if recorded is None:
        return _Observation(_Seen.UNPRIMED)
    try:
        observed = _stat_digest(root)
        token = _token(key, root, observed)
    except (OSError, ValueError):
        return _Observation(_Seen.UNPRIMED)
    if observed == recorded:
        with _VERIFIED_LOCK:
            if token in _VERIFIED:
                return _Observation(_Seen.CURRENT, stats=observed)
    if not _matches(root, manifest):
        return _Observation(_Seen.CORRUPT, vouched=recorded)
    if observed != recorded:
        return _Observation(_Seen.DRIFTED)
    with _VERIFIED_LOCK:
        _VERIFIED.add(token)
    return _Observation(_Seen.CURRENT, stats=observed)


def _repair(
    manager: WorldStorageManager,
    image: StoredFileImage,
    manifest: FileImageManifest,
    directory: Path,
    key: str,
    prime: Callable[[Path], None],
    cancelled: Callable[[], bool] | None = None,
) -> str:
    """Rebuild or re-prime one generation. The caller holds its exclusive lock.

    Every fact is re-established here: another process may have repaired the tree between
    the caller's observation and this lock. Cancellation between phases leaves at worst a
    verified, unprimed tree with no marker, which the next acquisition primes, or nothing,
    since a staging directory is always removed.
    """
    _check_cancelled(cancelled)
    root = directory / key
    marker = directory / (key + ".primed.json")
    for leftover in (
        *directory.glob(key + ".build.*"),
        *directory.glob(key + ".quarantine.*"),
        *directory.glob(key + ".primed.json.*"),
    ):
        _remove(leftover)
    recorded = _read_marker(marker, root, manifest)
    if not _matches(root, manifest):
        marker.unlink(missing_ok=True)
        recorded = None
        if root.exists() or root.is_symlink():
            quarantine = directory / (key + ".quarantine." + uuid.uuid4().hex)
            if root.is_dir() and not root.is_symlink():
                root.chmod(0o700)  # macOS renames a directory only when its owner may write it
            root.replace(quarantine)
            _remove(quarantine)
        staging = directory / (key + ".build." + uuid.uuid4().hex)
        try:
            staging.mkdir(mode=0o755)
            # Like every nested image directory, the root must freeze from 0755
            # regardless of umask. The enclosing cache stays owner-only.
            staging.chmod(0o755)
            _materialize(manager, image, manifest, staging, cancelled)
            staging.replace(root)
        finally:
            if staging.exists():
                _remove(staging)
        # Freeze after the rename; an interrupted freeze leaves a writable tree that the
        # next acquisition's read-only comparison rejects and rebuilds.
        _freeze(root)
        if not _matches(root, manifest):
            raise ValueError("built shared runtime differs from its stored image")
        _check_cancelled(cancelled)
        evict_idle_generations(directory, keep=KEEP_GENERATIONS, current=key)
    stats = _stat_digest(root)
    if recorded != stats:
        _check_cancelled(cancelled)
        prime(root)
        after = _stat_digest(root)
        if after != stats:
            # The primer only reads. A metadata change during it is tolerated when the
            # content still matches; only a content difference means the primer altered the tree.
            if not _matches(root, manifest):
                raise ValueError("priming changed the shared runtime")
            stats = after
        _write_marker(marker, root, manifest, stats)
    token = _token(key, root, stats)
    with _VERIFIED_LOCK:
        _VERIFIED.add(token)
    return stats


def _reprime(
    key: str,
    root: Path,
    marker: Path,
    manifest: FileImageManifest,
    prime: Callable[[Path], None],
    cancelled: Callable[[], bool] | None = None,
) -> str | None:
    """Prime again and re-record a generation whose metadata drifted over content already verified.

    Runs under the caller's shared lock, so live holders never block it. Eviction needs this
    generation's exclusive lock, so no cache process alters the tree while a holder exists;
    priming only reads; the marker write is atomic; and the content is hashed once more after
    priming, so the recorded digest never vouches for bytes this process did not verify.
    Returns ``None`` when the content no longer matches, which the exclusive path then repairs.
    """
    _check_cancelled(cancelled)
    prime(root)
    stats = _stat_digest(root)
    if not _matches(root, manifest):
        return None
    _write_marker(marker, root, manifest, stats)
    with _VERIFIED_LOCK:
        _VERIFIED.add(_token(key, root, stats))
    return stats


def _looks_current(root: Path, marker: Path, manifest: FileImageManifest, refused: set[str]) -> bool:
    """A lock-free hint that another process finished this generation; the shared-lock check decides.

    A marker whose recorded stat digest this acquisition already found to name wrong content is
    never a hint, so stat-preserving corruption keeps waiting for exclusive repair instead of
    cycling. A tree that merely lacked a marker refuses nothing: once another process primes it
    and records its unchanged digest, that marker is a hint.
    """
    recorded = _read_marker(marker, root, manifest)
    if recorded is None or recorded in refused:
        return False
    try:
        return _stat_digest(root) == recorded
    except (OSError, ValueError):
        return False


def _exclusive_or_current(
    fd: int,
    root: Path,
    marker: Path,
    manifest: FileImageManifest,
    refused: set[str],
    budget: _WaitBudget,
    cancelled: Callable[[], bool] | None,
    describe: Callable[[], str],
) -> bool:
    """Wait for the exclusive lock, or until another process has finished the generation.

    Returns ``True`` holding the exclusive lock, or ``False`` holding no lock once the generation
    looks current, so the caller takes the shared lock instead of queueing behind live holders.
    """
    started = time.monotonic()
    peek = started
    while True:
        _check_cancelled(cancelled)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
        now = time.monotonic()
        if now >= peek:
            if _looks_current(root, marker, manifest, refused):
                return False
            peek = now + _PEEK_SECONDS
        if now >= budget.deadline:
            raise _timed_out(fcntl.LOCK_EX, started, describe)
        time.sleep(min(0.025, max(0.0, budget.deadline - now)))


@contextmanager
def lease_shared_runtime(
    manager: WorldStorageManager,
    image: StoredFileImage,
    manifest: FileImageManifest,
    *,
    prime: Callable[[Path], None],
    wait_seconds: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Iterator[SharedRuntimeLease]:
    """Check one runtime generation under decision D6 and hold a shared lock on it.

    The caller must establish selected-history authority before calling this mechanism.
    The lock is held until the context exits. Preparation hands the same descriptor to
    its trusted supervisor, which keeps the lock after owner loss; an ordinary run holds
    it only in the calling process. Building a new generation evicts idle generations beyond
    ``KEEP_GENERATIONS`` by last use; a held generation is never evicted. ``wait_seconds``
    defaults to :func:`shared_runtime_wait_seconds`.

    The lock belongs to the process that acquired it. ``flock`` locks belong to the open file
    description, which a forked child shares, so a child leaving this context closes only its
    copy of the descriptor and never unlocks its parent's hold.
    """
    if manifest.ref != image.ref:
        raise ValueError("shared runtime citation and manifest disagree")
    if wait_seconds is None:
        wait_seconds = shared_runtime_wait_seconds()
    if not 0 < wait_seconds <= MAX_WAIT_SECONDS:
        raise ValueError(f"shared runtime wait must be between zero and {MAX_WAIT_SECONDS:.0f} seconds")
    key = hashlib.sha256((_POLICY + "\0" + manifest.ref.digest).encode()).hexdigest()
    directory = _cache_directory()
    lock = _lock_file(directory / (key + ".lock"))
    cleanup = RuntimeLockCleanup(lock)
    primary: BaseException | None = None
    root = directory / key
    marker = directory / (key + ".primed.json")
    budget = _WaitBudget(wait_seconds)
    # Marker-recorded stat digests whose content this acquisition found wrong; never taken as a hint.
    refused: set[str] = set()
    repairs = hints = 0

    def describe() -> str:
        return _wait_description(directory, key)

    try:
        _lock_until(lock, fcntl.LOCK_SH, budget.deadline, cancelled, describe)
        _record_use(lock)
        with budget.working():
            _verify_backing(manager, image, manifest)
        while True:
            # Held: the shared lock.
            with budget.working():
                found = _observe(key, root, marker, manifest)
                if found.seen is _Seen.DRIFTED:
                    reprimed = _reprime(key, root, marker, manifest, prime, cancelled)
                    if reprimed is not None:
                        found = _Observation(_Seen.CURRENT, stats=reprimed)
            if found.seen is _Seen.CURRENT:
                stats = cast("str", found.stats)
                break
            if max(repairs, hints) >= _REPAIR_ATTEMPTS:
                raise ValueError("shared runtime changed repeatedly while its lock was downgraded")
            # Refuse only a digest a present marker vouched for wrong content. An unprimed or
            # drifted tree may be intact; priming it keeps its stat digest, so refusing that
            # digest would hide the repaired generation's hint and queue this waiter behind
            # live holders.
            if found.vouched is not None:
                refused.add(found.vouched)
            # Drop shared ownership before requesting exclusive repair; _repair rechecks every
            # fact because another process may have repaired the tree meanwhile.
            fcntl.flock(lock, fcntl.LOCK_UN)
            if _exclusive_or_current(lock, root, marker, manifest, refused, budget, cancelled, describe):
                with budget.working():
                    _repair(manager, image, manifest, directory, key, prime, cancelled)
                repairs += 1
            else:
                hints += 1
            # flock does not convert atomically, so the observation repeats after downgrading.
            _lock_until(lock, fcntl.LOCK_SH, budget.deadline, cancelled, describe)
        yield SharedRuntimeLease(root, lock, stats, manifest, directory / (key + ".lock"))
    except BaseException as exc:
        primary = exc
        raise
    finally:
        cleanup.release(primary)
