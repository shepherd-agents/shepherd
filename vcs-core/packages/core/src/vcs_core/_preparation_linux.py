"""Fixed Linux ARM64 preparation launcher; isolated stdlib-only executable helper.

This is distinct from the task filesystem-write profile. It establishes read/exec
and metadata/process restrictions before replacing itself with the captured loader.
No user imports, task-supplied policy, child service or receipt owner lives here.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import sys
from pathlib import Path

LOADER = "runtime/lib/ld-linux-aarch64.so.1"
CERTIFICATE = "runtime/certificates/ca-certificates.crt"
CERTIFICATE_DIRECTORY = "runtime/certificates/empty"

# ARM64 syscall numbers, qualified against the Linux feasibility packet. All
# other calls refuse with EACCES; another syscall ABI is killed, not translated.
_ALLOW = (
    17,
    23,
    24,
    48,
    56,
    57,
    61,
    62,
    63,
    64,
    65,
    66,
    67,
    68,
    78,
    79,
    80,
    93,
    94,
    96,
    98,
    99,
    101,
    113,
    115,
    123,
    124,
    128,
    132,
    134,
    135,
    139,
    158,
    160,
    163,
    167,
    169,
    172,
    173,
    174,
    175,
    176,
    177,
    178,
    179,
    214,
    215,
    216,
    221,
    222,
    226,
    233,
    278,
    281,
    293,
    439,
)
# Landlock filesystem rights (ABI 1). The shared runtime root holds the loader, interpreter and
# every native library, so it alone may be executed from; the private task root holds submitted
# source and is readable only.
_EXECUTE = 1 << 0
_READ_FILE = 1 << 2
_READ_DIR = 1 << 3
RUNTIME_ACCESS = _EXECUTE | _READ_FILE | _READ_DIR
TASK_ACCESS = _READ_FILE | _READ_DIR
_LIBC = ctypes.CDLL(None, use_errno=True)
_LIBC.syscall.restype = ctypes.c_long


class _Ruleset(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scope", ctypes.c_uint64)]


class _Beneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _Filter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filters", ctypes.POINTER(_Filter))]


def available() -> bool:
    """Recognize this fixed ABI and unprivileged host; launch still fails closed."""
    if sys.platform != "linux" or platform.machine() != "aarch64":
        return False
    if len(set(os.getresuid())) != 1 or os.getuid() == 0:
        return False
    try:
        capabilities = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
        if any(int(capabilities[key].strip(), 16) for key in ("CapInh", "CapPrm", "CapEff", "CapAmb")):
            return False
        return bool(_LIBC.syscall(444, 0, 0, 1) >= 7)  # read/exec, truncate, ioctl and signal-scope support
    except (OSError, KeyError, ValueError):
        return False


def _checked(result: int) -> int:
    if result < 0:
        raise OSError(ctypes.get_errno(), "Linux preparation restriction failed")
    return result


def restrict_roots(runtime: Path, task: Path | None = None) -> None:
    """Read/execute beneath the shared runtime root, read-only beneath an optional task root.

    This matches the macOS preparation profile: executables are admitted from the runtime root
    only. Denying execute on the task root refuses a direct ``execve`` of a submitted file; it
    does not stop the interpreter from reading submitted source, nor native code that submitted
    source loads through the interpreter. Mutation and peers are denied beneath both roots.
    """
    if not available():
        raise OSError("Linux preparation requires ARM64, Landlock ABI 7+ and an unprivileged host")
    if not isinstance(runtime, Path) or (task is not None and not isinstance(task, Path)):
        raise ValueError("Linux preparation requires an exact runtime root and an optional task root")
    grants = ((runtime, RUNTIME_ACCESS),) if task is None else ((runtime, RUNTIME_ACCESS), (task, TASK_ACCESS))
    if any(not root.is_absolute() or not root.is_dir() for root, _access in grants):
        raise ValueError("Linux preparation read roots must be existing absolute directories")
    if task is not None:
        runtime_real, task_real = runtime.resolve(strict=True), task.resolve(strict=True)
        if runtime_real.is_relative_to(task_real) or task_real.is_relative_to(runtime_real):
            raise ValueError("Linux preparation read roots must be distinct and nonoverlapping")
    _checked(_LIBC.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    attr = _Ruleset((1 << 16) - 1, 0, 2)  # ABI-5 filesystem mask; ABI-6 signal scope
    rules = _checked(_LIBC.syscall(444, ctypes.byref(attr), ctypes.sizeof(attr), 0))
    try:
        for root, access in grants:
            directory = os.open(root, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = _Beneath(access, directory)
                _checked(_LIBC.syscall(445, rules, 1, ctypes.byref(rule), 0))
            finally:
                os.close(directory)
        _checked(_LIBC.syscall(446, rules, 0))
    finally:
        os.close(rules)

    allow, deny = 0x7FFF0000, 0x00050000 | 13
    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, 0xC00000B7), (0x06, 0, 0, 0x80000000), (0x20, 0, 0, 0)]
    # The worker may signal itself (including synchronization via SIGSTOP), never peers.
    instructions.extend(
        [(0x15, 0, 4, 129), (0x20, 0, 0, 16), (0x15, 1, 0, os.getpid()), (0x06, 0, 0, deny), (0x06, 0, 0, allow)]
    )
    # prlimit64: self only, never a same-UID supervisor/sibling.
    instructions.extend([(0x15, 0, 4, 261), (0x20, 0, 0, 16), (0x15, 1, 0, 0), (0x06, 0, 0, deny), (0x06, 0, 0, allow)])
    # fcntl: descriptor inheritance/status reads only. No F_SETOWN/F_SETFL SIGIO route.
    instructions.extend(
        [
            (0x15, 0, 6, 25),
            (0x20, 0, 0, 24),
            (0x15, 3, 0, 1),
            (0x15, 2, 0, 2),
            (0x15, 1, 0, 3),
            (0x06, 0, 0, deny),
            (0x06, 0, 0, allow),
        ]
    )
    for number in _ALLOW:
        instructions.extend([(0x15, 0, 1, number), (0x06, 0, 0, allow)])
    instructions.append((0x06, 0, 0, deny))
    filters = (_Filter * len(instructions))(*(_Filter(*item) for item in instructions))
    program = _Program(len(filters), filters)
    _checked(_LIBC.prctl(22, 2, ctypes.byref(program), 0, 0))  # PR_SET_SECCOMP, FILTER


def main() -> None:
    """Receive the runtime root, plus a declaration worker's private task root, and fixed argv.

    The runtime primer passes only the runtime root; a declaration worker passes both, and its
    task root is readable but never executable.
    """
    if len(sys.argv) not in (3, 4):
        raise SystemExit("usage: _preparation_linux.py RUNTIME_ROOT ARGV_JSON [TASK_ROOT]")
    root = Path(sys.argv[1])
    argv = json.loads(sys.argv[2])
    loader = root / LOADER
    os.environ["SSL_CERT_FILE"] = str(root / CERTIFICATE)
    os.environ["SSL_CERT_DIR"] = str(root / CERTIFICATE_DIRECTORY)
    command = [str(loader), "--inhibit-cache", "--library-path", str(root / "runtime/lib"), *argv]
    restrict_roots(root, Path(sys.argv[3]) if len(sys.argv) == 4 else None)
    os.execv(str(loader), command)  # noqa: S606 - fixed captured loader after native confinement


if __name__ == "__main__":
    main()
