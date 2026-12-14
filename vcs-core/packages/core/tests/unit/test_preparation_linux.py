"""Native Linux policy evidence through the production supervisor and stored image lease."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from vcs_core.runtime_api import PreparationLimits, PreparationRequest
from vcs_core.testing import (
    build_preparation_fixture,
    capture_preparation_fixture,
    local_preparation_available,
    local_preparation_profile,
    stored_preparation_fixture,
)

ATTACKS = r"""
import ctypes, errno, json, os, resource, socket, subprocess, threading
from pathlib import Path
checks = {}
outside = Path(os.environ['PROBE_OUTSIDE'])
image = Path(__file__).parents[1]
def denied(name, action):
    try: action()
    except OSError as exc: checks[name] = exc.errno == errno.EACCES
    else: checks[name] = False
denied('secret_read', lambda: (outside/'secret').read_bytes())
denied('control_read', lambda: (outside/'control').read_bytes())
denied('secret_write', lambda: (outside/'secret').write_bytes(b'bad'))
denied('truncate', lambda: os.truncate(outside/'secret', 0))
denied('rename', lambda: os.rename(outside/'secret', outside/'moved'))
denied('link', lambda: os.link(outside/'secret', image/'linked'))
denied('chmod', lambda: os.chmod(__file__, 0o777))
denied('utime', lambda: os.utime(__file__))
denied('xattr', lambda: os.setxattr(__file__, 'user.probe', b'bad'))
denied('peer_signal', lambda: os.kill(os.getppid(), 0))
denied('peer_proc', lambda: Path('/proc/'+str(os.getppid())+'/environ').read_bytes())
for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
    denied('socket_'+str(int(family)), lambda family=family: socket.socket(family))
denied('socketpair', socket.socketpair)
denied('subprocess', lambda: subprocess.run(['/bin/true'], check=True))
denied('spawn', lambda: os.posix_spawn('/bin/true', ['/bin/true'], {}))
denied('detach', os.setsid)
try:
    threading.Thread(target=lambda: None).start()
except RuntimeError:
    checks['thread'] = True
else:
    checks['thread'] = False
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
for name, number, args in (
    ('clone',220,(17,0,0,0,0)), ('clone3',435,(0,0)), ('io_uring',425,(0,0)),
    ('sysv_shm',194,(0,0,0)), ('ptrace',117,(-1,0,0,0)),
    ('process_vm',270,(os.getppid(),0,0,0,0,0)), ('pidfd_getfd',438,(-1,0,0)),
    ('memfd',279,(0,0)), ('peer_prlimit',261,(os.getppid(),7,0,0)),
):
    ctypes.set_errno(0)
    result=libc.syscall(number,*args)
    if name == 'clone' and result == 0: os._exit(91)
    if name == 'clone' and result > 0: os.waitpid(result,0)
    checks[name]=result == -1 and ctypes.get_errno() == errno.EACCES
try: os.fstat(127)
except OSError as exc: checks['inherited_fd']=exc.errno == errno.EBADF
else: checks['inherited_fd']=False
denied('outside_exec',lambda: os.execv(str(outside/'true'),['true']))
assert all(checks.values()), checks
def work(value: int) -> int: return value
work.__doc__=json.dumps(checks,sort_keys=True)
"""


def test_native_linux_profile_refuses_metadata_peers_ipc_and_threads(tmp_path):
    if sys.platform != "linux" or not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("Linux policy qualification requires the actual unprivileged ARM64 preparation host")
        pytest.skip("requires the qualified Linux preparation host")
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("secret", "control"):
        (outside / name).write_text("SYNTHETIC-CANARY")
    # Prove these ordinary same-UID resources are accessible before restriction.
    assert (outside / "secret").read_text() == "SYNTHETIC-CANARY"
    (outside / "secret").write_text("SYNTHETIC-CANARY")
    (outside / "true").write_bytes(b"not executed")
    (outside / "true").chmod(0o755)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
    os.kill(os.getpid(), 0)
    source = tmp_path / "source"
    build_preparation_fixture(source, {"bootstrap.py": ATTACKS + "\nprint(json.dumps(checks))\n"})
    task = source / "task/bootstrap.py"
    task.chmod(0o777)
    task.chmod(0o444)
    images = capture_preparation_fixture(source)
    core, policy, image = stored_preparation_fixture(tmp_path, images, profile=local_preparation_profile())
    request = PreparationRequest(
        "one",
        image,
        "runtime/bin/python3.12",
        "task/bootstrap.py",
        ("task", "runtime/lib/python3.12", "runtime/lib/python3.12/lib-dynload"),
        ".",
        {"PROBE_OUTSIDE": str(outside)},
        b"",
        PreparationLimits(wall_ms=10000),
        profile=image.profile,
    )
    with (outside / "secret").open("rb") as stream:
        os.dup2(stream.fileno(), 127, inheritable=True)
        try:
            result = core.preparation_capability(policy, image.image_request).prepare(request)
        finally:
            os.close(127)
    try:
        assert (result.outcome, result.returncode, result.cleanup.state) == ("exited", 0, "clean"), result
        checks = json.loads(result.stdout)
        assert len(checks) == 30
        assert all(checks.values()), checks
        assert (outside / "secret").read_text() == "SYNTHETIC-CANARY"
        assert (outside / "control").read_text() == "SYNTHETIC-CANARY"
        assert not (outside / "moved").exists()
    finally:
        assert image.close().state == "clean"


def test_native_linux_profile_reads_two_roots_and_refuses_a_third(tmp_path):
    """The production helper grants both read roots without opening either to writes."""
    if sys.platform != "linux" or not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("two-root qualification requires the actual unprivileged ARM64 preparation host")
        pytest.skip("requires the qualified Linux preparation host")
    roots = [tmp_path / name for name in ("shared", "private", "outside")]
    for root, name in zip(roots, ("shared", "private", "outside"), strict=True):
        root.mkdir()
        (root / "marker").write_text(name)
        assert (root / "marker").read_text() == name
    code = """
import errno, json, os, sys
from pathlib import Path
from vcs_core._preparation_linux import restrict_roots
shared, private, outside = map(Path, sys.argv[1:])
restrict_roots(shared, private)
result = {'shared': (shared/'marker').read_text(), 'private': (private/'marker').read_text()}
for name, path, flags in (
    ('outside_read', outside/'marker', os.O_RDONLY),
    ('shared_write', shared/'new', os.O_WRONLY | os.O_CREAT),
    ('private_write', private/'new', os.O_WRONLY | os.O_CREAT),
):
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        result[name] = exc.errno
    else:
        os.close(fd)
        result[name] = 'allowed'
print(json.dumps(result, sort_keys=True))
"""
    done = subprocess.run(
        [sys.executable, "-c", code, *(str(root.resolve()) for root in roots)],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert done.returncode == 0, done.stderr
    observed = json.loads(done.stdout)
    assert observed == {
        "shared": "shared",
        "private": "private",
        "outside_read": 13,
        "shared_write": 13,
        "private_write": 13,
    }


def test_native_linux_task_root_is_readable_but_never_executable(tmp_path):
    """A task-root file that executes unconfined is refused ``execve`` under the preparation profile.

    The same bytes then execute from the runtime root inside the same restricted process, so the
    refusal is the task root's missing execute right, not the loader, seccomp or the file itself.
    The fixture is the host's static glibc loader, which needs no other file to run ``--version``.
    """
    if sys.platform != "linux" or not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("task-root execute qualification requires the actual unprivileged ARM64 preparation host")
        pytest.skip("requires the qualified Linux preparation host")
    loader = Path("/lib/ld-linux-aarch64.so.1").resolve(strict=True)
    runtime, task = tmp_path / "runtime", tmp_path / "task"
    for root in (runtime, task):
        root.mkdir()
        (root / "tool").write_bytes(loader.read_bytes())
        (root / "tool").chmod(0o555)
    unconfined = subprocess.run(
        [str(task / "tool"), "--version"], capture_output=True, text=True, check=False, timeout=15
    )
    assert unconfined.returncode == 0, unconfined.stderr
    assert unconfined.stdout
    code = """
import json, os, sys
from pathlib import Path
from vcs_core._preparation_linux import restrict_roots
runtime, task = map(Path, sys.argv[1:])
restrict_roots(runtime, task)
result = {'task_read': (task/'tool').read_bytes()[:4] == b'\\x7fELF'}
try:
    os.execv(str(task/'tool'), [str(task/'tool'), '--version'])
except OSError as exc:
    result['task_execve'] = exc.errno
sys.stdout.write(json.dumps(result, sort_keys=True) + '\\n')
sys.stdout.flush()
os.execv(str(runtime/'tool'), [str(runtime/'tool'), '--version'])
"""
    done = subprocess.run(
        [sys.executable, "-c", code, str(runtime.resolve()), str(task.resolve())],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert done.returncode == 0, done.stderr
    first, _, rest = done.stdout.partition("\n")
    assert json.loads(first) == {"task_read": True, "task_execve": 13}
    assert rest == unconfined.stdout
