# under-test: vcs_core._posix_primitives
"""Numeric process identities and exclusive directory publication."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from vcs_core._posix_primitives import (
    MountEntry,
    _linux_process_identity,
    _parse_mountinfo,
    directory_info,
    process_identity,
    rename_exclusive,
)


def test_exclusive_move_preserves_an_existing_empty_directory(tmp_path: Path) -> None:
    staged, occupied, free = (tmp_path / name for name in ("staged", "occupied", "free"))
    staged.mkdir()
    occupied.mkdir()
    (staged / "marker").write_text("ours")
    identities = (staged.stat().st_ino, occupied.stat().st_ino)
    with pytest.raises(FileExistsError):
        rename_exclusive(staged, occupied)
    assert (staged.stat().st_ino, occupied.stat().st_ino) == identities
    assert not list(occupied.iterdir())
    rename_exclusive(staged, free)
    assert not staged.exists()
    assert free.stat().st_ino == identities[0]
    assert (free / "marker").read_text() == "ours"


def test_linux_start_uses_ticks_and_boot_after_final_parenthesis() -> None:
    boot = str(uuid.uuid4())
    raw = b"414 (a (s) ) n \n z) R " + b"3 " * 18 + b"422 5"
    alive = _linux_process_identity(414, raw, boot)
    assert alive == (f"{boot}:422", False)
    assert _linux_process_identity(414, raw, str(uuid.uuid4())) != alive
    assert _linux_process_identity(414, raw.replace(b") R ", b") Z "), boot) == (f"{boot}:422", True)
    assert _linux_process_identity(414, raw[:23], boot) is None
    assert _linux_process_identity(415, raw, boot) is None
    assert _linux_process_identity(414, raw, "") is None


def test_sanitized_subprocess_observes_same_parent_without_psutil() -> None:
    parent = process_identity(os.getpid())
    assert parent is not None
    assert not parent.zombie
    script = (
        "import os,sys; sys.modules['psutil'] = None; "
        "from vcs_core._posix_primitives import process_identity; "
        "print(process_identity(os.getppid()).started)"
    )
    for timezone in ("UTC", "Australia/Melbourne"):
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            check=True,
            text=True,
            env={"TZ": timezone, "LC_ALL": "C", "PATH": os.environ["PATH"]},
            timeout=15,
        )
        assert completed.stdout.strip() == parent.started


def test_zombie_is_distinct_from_an_unobservable_live_holder() -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            identity = process_identity(child.pid)
            if identity and identity.zombie:
                break
            time.sleep(0.02)
        else:
            pytest.fail("zombie was not identified by the kernel")
    assert process_identity(child.pid) is None


def test_private_directory_permits_owner_only_setgid_and_rejects_wider_modes(tmp_path: Path) -> None:
    target = tmp_path / "private"
    target.mkdir(mode=0o700)
    for allowed in (0o700, 0o500, 0o2700, 0o2500):
        target.chmod(allowed)
        try:
            assert directory_info(target, private=True).st_ino == target.lstat().st_ino
        finally:
            target.chmod(0o700)
    for refused in (0o750, 0o755, 0o2755, 0o1700):
        target.chmod(refused)
        try:
            with pytest.raises(PermissionError, match="owner-only"):
                directory_info(target, private=True)
        finally:
            target.chmod(0o700)


def test_parse_mountinfo_extracts_entries_and_rejects_malformed_lines() -> None:
    base = Path("/tmp/scratch dir")
    raw = (
        b"599 646 0:63 / /tmp/scratch\\040dir/ground/merged rw,nosuid,nodev,noatime shared:1 - "
        b"fuse.fuse-overlayfs fuse-overlayfs rw,user_id=1001,group_id=1001,default_permissions\n"
        b"602 646 0:64 /p/bind /tmp/scratch\\040dir/lit\\134040 rw,relatime - tmpfs tmpfs rw,inode64\n"
        b"605 646 0:64 / /tmp/scratch\\040dir-extra/ground/merged rw - fuse.fuse-overlayfs fuse-overlayfs rw\n"
        b"700 646 0:65 / /elsewhere/cr\rname rw - ext4 /dev/root rw\n"
    )
    entries = _parse_mountinfo(raw, base)
    assert entries == (
        MountEntry(
            root="/",
            mount_point=base / "ground" / "merged",
            fstype="fuse.fuse-overlayfs",
            source="fuse-overlayfs",
            super_options=("rw", "user_id=1001", "group_id=1001", "default_permissions"),
        ),
        MountEntry(
            root="/p/bind",
            mount_point=base / "lit\\040",
            fstype="tmpfs",
            source="tmpfs",
            super_options=("rw", "inode64"),
        ),
    )
    with pytest.raises(OSError, match="mount points"):
        _parse_mountinfo(b"599 646 0:63 / /tmp/x rw no-separator\n", Path("/tmp/x"))
    with pytest.raises(OSError, match="mount points"):
        _parse_mountinfo(b"599 646 0:63 / /tmp/x rw - ext4 /dev/root\n", Path("/tmp/x"))
