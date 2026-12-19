"""macOS installed-client evidence across devices and an unavailable volume.

Attach an owner-enabled, private APFS sparse image at a temporary mount point.
All clients are fresh processes. Unmount only the image created by this run.
"""

# ruff: noqa: INP001,T201
from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BIN = Path(sys.executable).parent
SHELL = BIN / "shepherd"


def _command(cwd: Path, *args: str | Path, env: dict[str, str], refuse: bool = False) -> str:
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=180, check=False)
    assert (result.returncode == 0) != refuse, (args, result.stdout, result.stderr)
    return result.stdout + (result.stderr if refuse else "")


def _identify(path: Path) -> dict:
    disk = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", str(path)], timeout=30))
    return {
        "path": str(path),
        "device": path.stat().st_dev,
        "filesystem": disk["FilesystemType"],
        "volume_uuid": disk["VolumeUUID"],
    }


def _exercise(root: Path, mount: Path, backend: str) -> dict:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root / "user"),
        "VCS_CORE_HOME": str(root / "data"),
        "VCS_CORE_CACHE_HOME": str(root / "cache"),
        "TMPDIR": str(mount / "tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for name in ("HOME", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "TMPDIR"):
        Path(env[name]).mkdir(mode=0o700)
    initial = mount / "checkout"
    initial.mkdir()
    restore_parent = mount / "new"
    restore_parent.mkdir()
    restored = restore_parent / "restored"
    control = Path(env["VCS_CORE_HOME"])
    assert control.stat().st_dev != initial.stat().st_dev == restore_parent.stat().st_dev

    def cli(cwd: Path, *args: str | Path, refuse: bool = False) -> str:
        return _command(cwd, *args, env=env, refuse=refuse)

    def info() -> dict:
        return json.loads(cli(root, SHELL, "workspace", "info", identifier, "--json"))

    (initial / "note").write_bytes(b"original")
    (initial / "note").chmod(0o600)
    cli(initial, SHELL, "init", "--backend", backend)
    client = """
import json, os, sys
from pathlib import Path
import shepherd as sp
with sp.open(".", backend="copy" if sys.argv[1] == "copy" else None) as ws:
    ws.edit("note", "selected").select()
    scratch = Path(os.environ["TMPDIR"]) / "vcs-core-overlay"
    targets = list(scratch.glob(ws.ref.id + "-*"))
    assert len(targets) == 1
    print(json.dumps([ws.ref.id, str(targets[0]), targets[0].stat().st_dev,
                      type(ws.mg._filesystem_overlay_substrate()._backend).__name__]))
"""
    identifier, scratch, scratch_device, carrier = json.loads(cli(initial, sys.executable, "-I", "-c", client, backend))
    assert scratch_device == initial.stat().st_dev
    assert not Path(scratch).exists()
    # diskutil accepts device nodes or mount points. Record actual st_dev at
    # each exercised path and require agreement with its verified volume.
    data_disk = _identify(Path("/System/Volumes/Data"))
    checkout_disk = _identify(mount)
    assert checkout_disk.pop("volume_uuid") != data_disk.pop("volume_uuid")
    paths = {
        "checkout": initial,
        "restore_parent": restore_parent,
        "store": Path(info()["store_path"]),
        "home": control,
        "cache": Path(env["VCS_CORE_CACHE_HOME"]),
        "scratch": Path(scratch),
    }
    devices = {}
    for key, path in paths.items():
        device = path.stat().st_dev if key != "scratch" else scratch_device
        volume = checkout_disk if key in {"checkout", "restore_parent", "scratch"} else data_disk
        assert volume["device"] == device
        devices[key] = {**volume, "path": str(path)}

    shutil.rmtree(initial)
    assert info()["state"] == "detached"
    cli(root, SHELL, "workspace", "restore", identifier, restored, "--json")
    prior = info()
    assert prior["state"] == "attached"
    assert (restored / "note").read_bytes() == b"selected"
    assert (restored / "note").stat().st_mode & 0o777 == 0o600
    assert "Would materialize 0 operations" in cli(restored, BIN / "vcs-core", "push", "--dry-run")
    assert restored.stat().st_dev == checkout_disk["device"]
    # The original checkout is on the data device. Only the destination will
    # disappear. A demonstrable unused attempt must become ineligible.
    source = root / "secondary"
    source.mkdir()
    (source / "document").write_text("independent")
    cli(source, SHELL, "init", "--backend", backend)
    entries = json.loads(cli(root, SHELL, "workspace", "list", "--json"))
    (pending_id,) = (r["workspace_id"] for r in entries if r["workspace_id"] != identifier)
    inspect = (SHELL, "workspace", "info", pending_id)
    restore = (SHELL, "workspace", "restore", pending_id)
    shutil.rmtree(source)
    pending_path = restore_parent / "pending"
    interrupt = """
import os, sys
from shepherd.cli import main
from vcs_core import _restore_protocol
_restore_protocol._prepare = lambda *args, **kwargs: os._exit(78)
main(["workspace", "restore", *sys.argv[1:]])
"""
    stopped = subprocess.run(
        [sys.executable, "-I", "-c", interrupt, pending_id, pending_path], cwd=root, env=env, check=False, timeout=90
    )
    assert stopped.returncode == 78
    offer = json.loads(cli(root, *inspect, "--json"))
    assert offer["restore"]["eligible_reason"] == "unused"
    assert offer["retire"]
    pending_record = Path(offer["store_path"]).parent / "installation.json"
    pending_before = pending_record.read_bytes()
    record = Path(prior["store_path"]).parent / "installation.json"
    before = record.read_bytes()
    subprocess.run(["hdiutil", "detach", "-quiet", str(mount)], check=True, timeout=60)
    assert not mount.is_mount()
    env["TMPDIR"] = str(root / "tmp")
    Path(env["TMPDIR"]).mkdir(mode=0o700)
    unavailable = json.loads(cli(root, *inspect, "--json"))
    assert "retire" not in unavailable
    assert "eligible_reason" not in unavailable["restore"]
    assert unavailable["attempt_id"] == offer["attempt_id"]
    assert "--retire-attempt" not in cli(root, *inspect)
    for args in [(pending_path,), ("--retire-attempt", offer["attempt_id"])]:
        denied = cli(root, *restore, *args, "--json", refuse=True)
        assert "Traceback" not in denied, denied
        assert pending_record.read_bytes() == pending_before
        assert not pending_path.exists()
    absent = info()
    assert absent["state"] == "unknown", absent
    assert absent["checkpoint"] == prior["checkpoint"]
    other = root / "other"
    refusal = cli(root, SHELL, "workspace", "restore", identifier, other, "--json", refuse=True)
    disposal = cli(root, SHELL, "workspace", "delete", identifier, refuse=True)
    assert "Verify the workspace association" in disposal, disposal
    assert not other.exists()
    assert record.read_bytes() == before
    assert not restored.exists()
    return {
        "system": platform.platform(),
        "architecture": platform.machine(),
        "uid": os.getuid(),
        "device_evidence": devices,
        "backend": carrier,
        "cross_device": "restored",
        "unmounted": absent["state"],
        "pending_retirement": "refused",
        "restore_refusal": refusal.strip(),
        "disposal_refusal": disposal.strip(),
    }


def main() -> None:
    """Exercise checkout loss on an isolated APFS volume, then detach it."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("auto", "copy"), default="auto")
    args = parser.parse_args()
    if not __debug__ or sys.platform != "darwin":
        raise RuntimeError("This evidence requires macOS with assertions enabled.")
    root = Path(tempfile.mkdtemp(prefix="shepherd-volume-")).resolve()
    mount = root / "mounted"
    mount.mkdir()
    image = root / "fixture.sparseimage"
    try:
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-quiet",
                "-type",
                "SPARSE",
                "-size",
                "256m",
                "-fs",
                "APFS",
                "-volname",
                "ShepherdFixture",
                str(image),
            ],
            check=True,
            timeout=90,
        )
        subprocess.run(
            ["hdiutil", "attach", "-quiet", "-nobrowse", "-owners", "on", "-mountpoint", str(mount), str(image)],
            check=True,
            timeout=90,
        )
        assert mount.is_mount()
        assert mount.stat().st_uid == os.getuid()
        print(json.dumps(_exercise(root, mount, args.backend), sort_keys=True))
    finally:
        if mount.is_mount():
            subprocess.run(["hdiutil", "detach", "-quiet", str(mount)], check=True, timeout=60)
        if not mount.is_mount():
            shutil.rmtree(root)


if __name__ == "__main__":
    main()
