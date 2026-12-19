# under-test: vcs_core._carrier_storage
"""Managed carrier roots must remain identifiable after rename, crash or replacement."""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import vcs_core._carrier_storage as carrier_storage
from vcs_core import ActivationError, InvalidRepositoryStateError
from vcs_core._carrier_storage import (
    carrier_scratch,
    create_carrier_scratch,
    release_carrier_scratch,
    verified_scratch,
)
from vcs_core.runtime_api import VcsCore, disposal_token, dispose, initialize_project, resolve_installation


def _install(project: Path):
    project.mkdir()
    (project / "hello").write_bytes(b"selected")
    initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    item = resolve_installation(project)
    assert item is not None
    return item


def test_reopen_and_cleanup_scratch(tmp_path: Path) -> None:
    project = tmp_path / "project"
    item = _install(project)
    root = tmp_path / "scratch"
    target = create_carrier_scratch(item, root)
    assert target.name == f"{item.workspace_id}-{item.attachment.attachment_id}"
    assert target.parent == root
    assert not target.is_relative_to(item.data_home)
    assert create_carrier_scratch(item, root) == target
    neighbor = target.with_name("unrelated")
    neighbor.mkdir()
    (target / "clones").mkdir()
    (target / "clones" / "link").symlink_to(neighbor, target_is_directory=True)
    assert verified_scratch(resolve_installation(project)) == (target,)
    release_carrier_scratch(item)
    assert neighbor.exists()
    assert not target.exists()
    assert verified_scratch(resolve_installation(project)) == ()
    assert create_carrier_scratch(item, root) == target
    release_carrier_scratch(item)


def test_replaced_scratch_and_unknown_neighbor_remain_intact(tmp_path: Path) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    target.rename(tmp_path / "original")
    target.mkdir(mode=0o700)
    marker = target / "unrelated"
    marker.write_text("keep")
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        release_carrier_scratch(item)
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        create_carrier_scratch(item, scratch)
    assert marker.read_text() == "keep"


def test_scratch_rejects_overlapping_roots_and_preexisting_occupant(tmp_path: Path) -> None:
    item = _install(tmp_path / "project")
    for path in (item.data_home, item.store_path, item.attachment.project, tmp_path):
        with pytest.raises(InvalidRepositoryStateError, match="overlaps"):
            carrier_scratch(item, path)
    scratch = tmp_path / "scratch"
    unowned = carrier_scratch(item, scratch)
    unowned.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        create_carrier_scratch(item, scratch)
    assert not list(unowned.iterdir())


def test_stale_activation_never_claims_a_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    installed = _install(project)
    core = VcsCore(os.fspath(project), substrates=[])
    project.rename(tmp_path / "moved")
    project.mkdir()
    with pytest.raises(ActivationError, match="attachment changed"):
        core.activate()
    assert not (installed.store_path / "session.lock").exists()


def _prepare_overlay_dirs(target: Path, *layers: tuple[str, ...]) -> None:
    for parts in layers:
        layer_root = target.joinpath(*parts)
        for name in ("upper", "work", "merged"):
            (layer_root / name).mkdir(parents=True, exist_ok=True)


def _fuse_entry(mount_point: Path, *, uid: int | None = None, root: str = "/") -> carrier_storage.MountEntry:
    owner_uid = os.getuid() if uid is None else uid
    return carrier_storage.MountEntry(
        root=root,
        mount_point=mount_point,
        fstype="fuse.fuse-overlayfs",
        source="fuse-overlayfs",
        super_options=("rw", f"user_id={owner_uid}", f"group_id={os.getgid()}", "default_permissions"),
    )


def test_orphaned_carrier_fuse_mounts_reclaim_deepest_first_and_reject_foreign_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    _prepare_overlay_dirs(target, ("ground",), ("scopes", "child-1"))

    ground_merged = target / "ground" / "merged"
    scope_merged = target / "scopes" / "child-1" / "merged"
    mounted: list[carrier_storage.MountEntry] = [_fuse_entry(ground_merged), _fuse_entry(scope_merged)]
    unmounted: list[list[str]] = []
    real_run = subprocess.run

    def fake_mounts(path: Path) -> tuple[carrier_storage.MountEntry, ...]:
        return tuple(entry for entry in mounted if entry.mount_point.is_relative_to(path))

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if command and Path(str(command[0])).name in {"fusermount3", "fusermount", "umount"}:
            unmounted.append([str(part) for part in command])
            mount_path = Path(str(command[-1]))
            mounted[:] = [entry for entry in mounted if entry.mount_point != mount_path]
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(carrier_storage, "mounts_under", fake_mounts)
    monkeypatch.setattr(carrier_storage, "contains_mount", lambda path: bool(fake_mounts(path)))
    monkeypatch.setattr(carrier_storage.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(carrier_storage.subprocess, "run", fake_run)

    current = resolve_installation(project)
    assert current is not None
    # Strict verification still refuses mounts so inert inspection never walks into overlays.
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        verified_scratch(current)
    assert verified_scratch(current, allow_carrier_mounts=True) == (target,)

    # Simulate VcsCore.activate() owning session.lock in this process before substrate activation.
    core = VcsCore(os.fspath(project), substrates=[])
    core.activate()
    try:
        assert create_carrier_scratch(item, scratch) == target
        assert [cmd[-1] for cmd in unmounted] == [str(scope_merged), str(ground_merged)]
        assert not mounted

        # Foreign bind mounts, wrong UIDs, wrong paths, and stacked foreign mounts all fail closed.
        foreign_cases = [
            [_fuse_entry(ground_merged, uid=os.getuid() + 1)],
            [_fuse_entry(ground_merged, root="/subdir")],
            [_fuse_entry(target)],
            [_fuse_entry(target / "ground" / "upper")],
            [carrier_storage.MountEntry("/", ground_merged, "tmpfs", "tmpfs", ("rw",))],
            [
                _fuse_entry(ground_merged),
                carrier_storage.MountEntry("/", ground_merged, "ext4", "/dev/sda1", ("rw",)),
            ],
            [
                carrier_storage.MountEntry(
                    "/",
                    ground_merged,
                    "overlay",
                    "overlay",
                    ("rw", "upperdir=/elsewhere/upper", "workdir=/elsewhere/work"),
                )
            ],
        ]
        for case in foreign_cases:
            mounted[:] = case
            unmounted.clear()
            with pytest.raises(InvalidRepositoryStateError, match="replaced"):
                create_carrier_scratch(item, scratch)
            assert not unmounted
    finally:
        core.deactivate()


def test_orphaned_carrier_mount_refuses_other_live_session_and_supports_disposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    _prepare_overlay_dirs(target, ("ground",))
    ground_merged = target / "ground" / "merged"

    mounted: list[carrier_storage.MountEntry] = [_fuse_entry(ground_merged)]
    unmounted: list[list[str]] = []
    real_run = subprocess.run

    def fake_mounts(path: Path) -> tuple[carrier_storage.MountEntry, ...]:
        return tuple(entry for entry in mounted if entry.mount_point.is_relative_to(path))

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if command and Path(str(command[0])).name in {"fusermount3", "fusermount", "umount"}:
            unmounted.append([str(part) for part in command])
            mount_path = Path(str(command[-1]))
            mounted[:] = [entry for entry in mounted if entry.mount_point != mount_path]
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(carrier_storage, "mounts_under", fake_mounts)
    monkeypatch.setattr(carrier_storage, "contains_mount", lambda path: bool(fake_mounts(path)))
    monkeypatch.setattr(carrier_storage.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(carrier_storage.subprocess, "run", fake_run)

    # Another live session blocks unmounting.
    core = VcsCore(os.fspath(project), substrates=[])
    core.activate()
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(
                carrier_storage,
                "_read_lock",
                lambda _p: SimpleNamespace(pid=os.getpid() + 99999, start_time="other", age=1.0),
            )
            scoped.setattr(carrier_storage, "_holder_is_gone", lambda _h: False)
            with pytest.raises(InvalidRepositoryStateError, match="active session"):
                create_carrier_scratch(item, scratch)
        assert not unmounted
    finally:
        core.deactivate()

    # Once the crashed session is gone, disposal_token stays read-only and dispose unmounts and removes scratch.
    token = disposal_token(item.workspace_id, validate=lambda _wid: {})
    assert len(mounted) == 1
    assert not unmounted
    dispose(item.workspace_id, token, validate=lambda _wid: {})
    assert not mounted
    assert [cmd[-1] for cmd in unmounted] == [str(ground_merged)]
    assert not target.exists()


def test_kernel_overlay_root_verification_enotconn_and_same_process_release_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    _prepare_overlay_dirs(target, ("ground",))
    ground = target / "ground"
    ground_merged = ground / "merged"

    mounted: list[carrier_storage.MountEntry] = []
    unmounted: list[list[str]] = []
    real_run = subprocess.run
    unmount_exit = 0
    keep_residual = False

    def fake_mounts(path: Path) -> tuple[carrier_storage.MountEntry, ...]:
        return tuple(entry for entry in mounted if entry.mount_point.is_relative_to(path))

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if command and Path(str(command[0])).name in {"fusermount3", "fusermount", "umount"}:
            unmounted.append([str(part) for part in command])
            if unmount_exit != 0:
                return subprocess.CompletedProcess(command, unmount_exit, "", "busy")
            if not keep_residual:
                mount_path = Path(str(command[-1]))
                mounted[:] = [entry for entry in mounted if entry.mount_point != mount_path]
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(carrier_storage, "mounts_under", fake_mounts)
    monkeypatch.setattr(carrier_storage, "contains_mount", lambda path: bool(fake_mounts(path)))
    monkeypatch.setattr(carrier_storage.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(carrier_storage.subprocess, "run", fake_run)

    # Under root (geteuid == 0), only exact matching upperdir/workdir kernel overlays pass;
    # foreign rw and foreign ro lowerdir-only overlays must fail closed.
    with monkeypatch.context() as as_root:
        as_root.setattr(carrier_storage.os, "geteuid", lambda: 0)
        for foreign in (
            carrier_storage.MountEntry(
                "/",
                ground_merged,
                "overlay",
                "overlay",
                ("ro", "relatime", "lowerdir=/var/lib/containers/layer1:/var/lib/containers/layer2"),
            ),
            carrier_storage.MountEntry(
                "/",
                ground_merged,
                "overlay",
                "overlay",
                ("rw", "upperdir=/elsewhere/upper", "workdir=/elsewhere/work"),
            ),
        ):
            mounted[:] = [foreign]
            unmounted.clear()
            with pytest.raises(InvalidRepositoryStateError, match="replaced"):
                create_carrier_scratch(item, scratch)
            assert not unmounted

        valid_kernel = carrier_storage.MountEntry(
            "/",
            ground_merged,
            "overlay",
            "overlay",
            ("rw", f"upperdir={ground / 'upper'}", f"workdir={ground / 'work'}"),
        )
        mounted[:] = [valid_kernel]
        assert create_carrier_scratch(item, scratch) == target
        assert unmounted == [["/usr/bin/umount", str(ground_merged)]]
        assert not mounted

    # A disconnected fuse-overlayfs daemon (ENOTCONN on lstat of merged) is still cleanly unmounted.
    real_dir_info = carrier_storage.directory_info

    def enotconn_on_merged(path: Path, *, private: bool = False) -> os.stat_result:
        if path == ground_merged:
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected", str(path))
        return real_dir_info(path, private=private)

    mounted[:] = [_fuse_entry(ground_merged)]
    unmounted.clear()
    with monkeypatch.context() as dead_fuse:
        dead_fuse.setattr(carrier_storage, "directory_info", enotconn_on_merged)
        assert create_carrier_scratch(item, scratch) == target
    assert unmounted == [["/usr/bin/fusermount3", "-u", str(ground_merged)]]

    # Non-zero unmount exit (EBUSY) and residual mounts after unmount both fail closed.
    mounted[:] = [_fuse_entry(ground_merged)]
    unmount_exit = 1
    with pytest.raises(InvalidRepositoryStateError, match="cannot unmount orphaned carrier overlay"):
        create_carrier_scratch(item, scratch)
    assert target.exists()
    unmount_exit = 0

    keep_residual = True
    with pytest.raises(InvalidRepositoryStateError, match="still contains a mount"):
        create_carrier_scratch(item, scratch)
    keep_residual = False

    # Same-process live session refuses direct release_carrier_scratch while overlays remain mounted.
    core = VcsCore(os.fspath(project), substrates=[])
    core.activate()
    try:
        mounted[:] = [_fuse_entry(ground_merged)]
        unmounted.clear()
        with pytest.raises(InvalidRepositoryStateError, match="active session"):
            release_carrier_scratch(item)
        assert not unmounted
        assert target.exists()

        # Switching to a different scratch root refuses without unmounting if recovery is pending,
        # and unmounts + removes old scratch when idle.
        other_root = tmp_path / "other-scratch"
        (item.store_path / "lifecycle-run.json").write_text("{}")
        try:
            with pytest.raises(InvalidRepositoryStateError, match="required for recovery"):
                create_carrier_scratch(item, other_root)
            assert not unmounted
        finally:
            (item.store_path / "lifecycle-run.json").unlink()
        moved = create_carrier_scratch(item, other_root)
        assert moved.parent == other_root
        assert not target.exists()
        assert unmounted == [["/usr/bin/fusermount3", "-u", str(ground_merged)]]
    finally:
        core.deactivate()
    release_carrier_scratch(item)


def test_carrier_mount_rejects_symlinks_and_unverifiable_session_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    _prepare_overlay_dirs(target, ("ground",))
    ground_merged = target / "ground" / "merged"
    outside = tmp_path / "outside"
    outside.mkdir()

    mounted: list[carrier_storage.MountEntry] = [_fuse_entry(ground_merged)]
    monkeypatch.setattr(
        carrier_storage,
        "mounts_under",
        lambda path: tuple(entry for entry in mounted if entry.mount_point.is_relative_to(path)),
    )
    monkeypatch.setattr(carrier_storage, "contains_mount", lambda path: bool(mounted))

    # Symlink on merged or upper fails closed.
    ground_merged.rmdir()
    ground_merged.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        create_carrier_scratch(item, scratch)
    ground_merged.unlink()
    ground_merged.mkdir()

    (target / "ground" / "upper").rmdir()
    (target / "ground" / "upper").symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        create_carrier_scratch(item, scratch)
    (target / "ground" / "upper").unlink()
    (target / "ground" / "upper").mkdir()

    # Corrupt session.lock fails closed without unmounting.
    (item.store_path / "session.lock").write_text("corrupt-lock")
    with pytest.raises(InvalidRepositoryStateError, match="Cannot verify the existing session record"):
        create_carrier_scratch(item, scratch)
    (item.store_path / "session.lock").unlink()
    mounted.clear()
    release_carrier_scratch(item)
