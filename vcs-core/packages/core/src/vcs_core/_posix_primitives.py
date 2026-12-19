"""Small host operations shared by workspace discovery, locking and publication."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import stat
import struct
import sys
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PROCESS_INFO = struct.Struct("=IIII104xQQ")  # Darwin proc_bsdinfo (sys/proc_info.h)
_DARWIN = sys.platform == "darwin"
_LINUX = sys.platform == "linux"


class ProcessIdentity(NamedTuple):
    """Kernel start identity and terminal process status from the same observation."""

    started: str
    zombie: bool


def _linux_process_identity(pid: int, raw: bytes, boot: str) -> ProcessIdentity | None:
    # comm may itself contain parentheses, whitespace and newlines.
    prefix, separator, suffix = raw.rpartition(b") ")
    fields = suffix.split()
    if not separator or not prefix.startswith(f"{pid} (".encode()) or len(fields) < 20:
        return None
    try:
        if not fields[19].isdigit() or str(uuid.UUID(boot)) != boot:
            return None
        return ProcessIdentity(f"{boot}:{int(fields[19])}", fields[0] in {b"Z", b"X"})
    except ValueError:
        return None


def process_identity(pid: int) -> ProcessIdentity | None:
    """Return None on a missing, inaccessible or truncated kernel record."""
    if not 0 < pid <= 2**31 - 1:
        return None
    try:
        if _LINUX:
            return _linux_process_identity(
                pid,
                Path(f"/proc/{pid}/stat").read_bytes(),
                Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
            )
        if _DARWIN:
            buf = ctypes.create_string_buffer(_PROCESS_INFO.size)
            proc_pidinfo = ctypes.CDLL(None, use_errno=True).proc_pidinfo
            proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            # PROC_PIDTBSDINFO. A nonzero third argument includes zombies.
            if proc_pidinfo(pid, 3, 1, buf, len(buf)) != len(buf):
                return None
            _, status, _, actual_pid, seconds, micros = _PROCESS_INFO.unpack(buf)
            if actual_pid == pid and seconds and micros < 1_000_000:
                return ProcessIdentity(f"{seconds}.{micros:06d}", status == 5)  # SZOMB
    except (OSError, AttributeError, UnicodeError):
        return None
    return None


class MountEntry(NamedTuple):
    """One parsed Linux ``/proc/self/mountinfo`` record."""

    root: str
    mount_point: Path
    fstype: str
    source: str
    super_options: tuple[str, ...]


def _unescape_mountinfo(raw: bytes) -> str:
    for encoded, plain in ((b"\\040", b" "), (b"\\011", b"\t"), (b"\\012", b"\n"), (b"\\134", b"\\")):
        raw = raw.replace(encoded, plain)
    return os.fsdecode(raw)


def _parse_mountinfo(raw: bytes, path: Path) -> tuple[MountEntry, ...]:
    entries: list[MountEntry] = []
    for line in raw.split(b"\n"):
        if not line:
            continue
        fields = line.split(b" ")
        try:
            separator = fields.index(b"-", 6)
        except ValueError as exc:
            raise OSError("cannot verify private mount points") from exc
        if len(fields) < separator + 4:
            raise OSError("cannot verify private mount points")
        mounted = Path(_unescape_mountinfo(fields[4]))
        if mounted.is_relative_to(path):
            entries.append(
                MountEntry(
                    root=_unescape_mountinfo(fields[3]),
                    mount_point=mounted,
                    fstype=_unescape_mountinfo(fields[separator + 1]),
                    source=_unescape_mountinfo(fields[separator + 2]),
                    super_options=tuple(_unescape_mountinfo(fields[separator + 3]).split(",")),
                )
            )
    return tuple(entries)


def mounts_under(path: Path) -> tuple[MountEntry, ...]:
    """Return every Linux mount point at or under ``path`` from ``/proc/self/mountinfo``."""
    if not _LINUX:
        return ()
    return _parse_mountinfo(Path("/proc/self/mountinfo").read_bytes(), path)


def contains_mount(path: Path) -> bool:
    """Reject Linux bind mounts, including those on the same device.

    Callers also compare device numbers while walking a private tree. Linux
    exposes the namespace's actual mount points, including file bind mounts.
    """
    return bool(mounts_under(path))


def directory_info(path: Path, *, private: bool = False) -> os.stat_result:
    """Reject a link, a non-directory or a foreign administrative root."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f"expected a directory owned by this user at {path}")
    # Permit kernel-inherited S_ISGID on owner-only directories (Linux setgid parents).
    if private and stat.S_IMODE(info.st_mode) not in (0o700, 0o500, 0o2700, 0o2500):
        raise PermissionError(f"expected an owner-only directory at {path}")
    return info


@contextmanager
def directory_fd(path: Path) -> Iterator[int]:
    """Pin an existing directory and refuse a final symlink or an exchanged inode."""
    before = path.lstat()
    fd = os.open(path, _DIRECTORY_FLAGS)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise PermissionError(f"directory changed during open: {path}")
        yield fd
    finally:
        os.close(fd)


def canonical_directory(path: Path) -> Path:
    """Ask the filesystem for the spelling of a present directory."""
    resolved = path.resolve(strict=True)
    with directory_fd(resolved) as fd:
        if _DARWIN:
            # Darwin F_GETPATH returns up to MAXPATHLEN bytes, including a NUL.
            resolved = Path(os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).split(b"\0", 1)[0]))
        if not os.path.samestat(resolved.lstat(), os.fstat(fd)):
            raise PermissionError(f"directory changed during discovery: {path}")
    return resolved


def sync_directory(path: Path) -> None:
    """Persist a newly published, replaced or removed directory entry."""
    with directory_fd(path) as fd:
        os.fsync(fd)


def private_directory(path: Path) -> None:
    """Create one private directory under an already verified parent."""
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        sync_directory(path.parent)
    directory_info(path, private=True)


def read_owned_file(path: Path, *, maximum: int) -> bytes:
    """Read bounded control bytes without following links or blocking on a FIFO."""
    with directory_fd(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_size > maximum
                or info.st_mode & 0o022
            ):
                raise PermissionError(f"unsafe workspace metadata at {path}")
            payload = stream.read(maximum + 1)
            if len(payload) != info.st_size or not os.path.samestat(path.lstat(), info):
                raise PermissionError(f"workspace metadata changed at {path}")
            return payload


def rename_exclusive(source: Path, destination: Path) -> None:
    """Publish a sibling file or directory without ever replacing an occupied name."""
    if source.parent != destination.parent:
        raise ValueError("exclusive move requires a common parent")
    with directory_fd(source.parent) as fd:
        library = ctypes.CDLL(None, use_errno=True)
        try:
            if _DARWIN:
                rename = library.renameatx_np
                flag = 4  # RENAME_EXCL
            elif _LINUX:
                rename = library.renameat2
                flag = 1  # RENAME_NOREPLACE
            else:
                raise OSError(errno.EOPNOTSUPP, "exclusive move unavailable")
        except AttributeError as exc:
            raise OSError(errno.EOPNOTSUPP, "exclusive move unavailable") from exc
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if rename(fd, os.fsencode(source.name), fd, os.fsencode(destination.name), flag):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), destination)
        os.fsync(fd)


def publish_bytes(path: Path, payload: bytes, *, exclusive: bool = False) -> None:
    """Sync complete private bytes before atomic publication in their directory."""
    with directory_fd(path.parent) as parent:
        name = ".stage-" + uuid.uuid4().hex
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=parent)
        published = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(fd)
            if exclusive:
                rename_exclusive(path.with_name(name), path)
            else:
                os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            published = True
            os.fsync(parent)
        finally:
            if not published:
                # The move may have succeeded before directory sync failed.
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=parent)
