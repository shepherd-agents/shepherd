"""Check runner filesystems and exercise exact archives in isolated client environments."""

# ruff: noqa: INP001
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import runpy
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TESTING = ROOT / "scripts/testing"
STORY = ROOT / "examples/workspace-handles/continue_after_apply.py"
HELP = ROOT / "docs/_generated/shepherd/cli-help.json"
MINORS = ("3.11", "3.12", "3.13", "3.14")
RUNNERS = {("Linux", "x86_64"): "X64", ("Linux", "aarch64"): "ARM64", ("Darwin", "arm64"): "ARM64"}


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def _emit(**fields: object) -> None:
    print(json.dumps({"commit": os.getenv("GITHUB_SHA"), **fields}, sort_keys=True), flush=True)


def _host() -> dict:
    system, machine = platform.system(), platform.machine()
    native = RUNNERS.get((system, machine))
    _require(native is not None and os.getenv("RUNNER_ARCH", native) == native, "Unsupported or translated runner")
    host = {"os": system, "architecture": machine, "kernel": platform.release(), "uid": os.getuid()}
    host["minute_weight"] = 10 if system == "Darwin" else 1
    if system == "Linux":
        caps = {
            k: int(v, 16)
            for k, v in (
                line.split(":")
                for line in Path("/proc/self/status").read_text().splitlines()
                if line.startswith(("CapEff:", "CapAmb:", "CapPrm:", "CapInh:"))
            )
        }
        _require(os.geteuid() != 0 and len(caps) == 4 and not any(caps.values()), "Require unprivileged Linux")
        _require(platform.libc_ver()[0] == "glibc", "Require Linux with glibc")
        host.update(capabilities=caps, libc=platform.libc_ver())
    return host


def _filesystem(path: Path) -> str:
    if sys.platform == "linux":
        return subprocess.check_output(["stat", "-f", "-c", "%T", path], text=True, timeout=30).strip()
    device = subprocess.check_output(["df", "-P", path], text=True, timeout=30).splitlines()[-1].split()[0]
    disk = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", device], timeout=30))
    return disk["FilesystemType"]


def _filesystems(host: dict) -> None:
    # Probe the effective client scratch directory before building. Linux
    # also uses the runner's existing tmpfs for a separate checkout control.
    check = runpy.run_path(str(TESTING / "workspace_filesystem.py"))["check_directory_move"]
    primary = Path(tempfile.gettempdir()).resolve(strict=True)
    roots = [primary]
    if sys.platform == "linux":
        shared = Path("/dev/shm").resolve(strict=True)
        _require(_filesystem(shared) == "tmpfs", "Expected a Linux shared-memory tmpfs")
        _require(shared.stat().st_dev != primary.stat().st_dev, "Require distinct Linux filesystems")
        roots.append(shared)
    for root in roots:
        result = check(root)
        _require(result["occupied"] == "EEXIST" and result["free"] == "moved", "Exclusive directory check incomplete")
        _emit(case="exclusive-directory-move", host=host, filesystem=_filesystem(root), evidence=result)


def _archives(pair: Path) -> tuple[Path, Path]:
    files = sorted(pair.iterdir())
    _require(len(files) == 2 and all(p.is_file() and not p.is_symlink() for p in files), "Require one clean pair")
    wheel, sdist = files
    stem = wheel.name.removesuffix("-py3-none-any.whl")
    _require(
        stem.startswith("shepherd_ai-") and stem != wheel.name and sdist.name == stem + ".tar.gz",
        "Expected matching wheel and source distribution",
    )
    return wheel, sdist


def _restore_result(text: str, *, backend: str) -> dict:
    receipt = json.loads(text)
    _require(bool(re.fullmatch("ws-[a-f0-9]{32}", receipt["identity"]["id"])), "Missing workspace identity")
    _require(
        bool(re.fullmatch("ws-[a-f0-9]{32}", receipt.get("fresh", ""))) and receipt["fresh"] != receipt["identity"]["id"],
        "Missing separate workspace after path reuse",
    )
    names = ("first", "captured", "chosen", "caller", "local", "successor")
    runs = {receipt[name] for name in names}
    _require(len(runs) == len(names) and all(run.startswith("run-") for run in runs), "Missing independent edit runs")
    _require(bool(receipt["attachment_id"] and receipt["attempt_id"]), "Missing restore receipt")
    _require(bool(receipt["carrier"]), "Missing carrier evidence")
    if backend == "copy":
        _require(receipt["carrier"] == "CopyCarrierBackend", "Forced copy did not run")
    return receipt


def _install(root: Path, archive: Path, client: str, *, extras: bool = False) -> Path:
    name = "extras" if extras else "consumer"
    python = root / name / "bin/python"
    target = f"shepherd-ai[all] @ {archive.as_uri()}" if extras else str(archive)
    subprocess.run(["uv", "venv", "--no-config", "--python", client, name], cwd=root, check=True, timeout=300)
    # Rebuild the sdist for this interpreter. Do not reuse any previous wheel.
    subprocess.run(
        ["uv", "pip", "install", "--no-config", "--no-cache", "--python", python, target],
        cwd=root,
        check=True,
        timeout=600,
    )
    subprocess.run(["uv", "pip", "check", "--no-config", "--python", python], cwd=root, check=True, timeout=60)
    return python


def _targeted(client: str, archive: Path) -> bool:
    return client == "3.12" and archive.suffix == ".whl"


def _target_evidence(case: str, text: str) -> list[dict]:
    rows = [json.loads(line) for line in text.splitlines()]
    if case == "ownership":
        passed = {row["case"] for row in rows if row["result"] == "passed" and row["psutil_installed"] is False}
        _require(
            passed == {"daemon", "setup", "repair", "writers", "cache", "disposal", "disposal-retry"}
            and len(rows) == 7,
            "Incomplete ownership evidence",
        )
        _require(
            any(r["case"] == "daemon" and r["pid_reuse"] == "detected" and r["locales"] == 2 for r in rows),
            "Missing daemon identity evidence",
        )
    elif case == "volume-unavailable":
        (volume,) = rows
        _require(
            volume["cross_device"] == "restored"
            and volume["unmounted"] == "unknown"
            and volume["pending_retirement"] == "refused"
            and bool(volume["restore_refusal"] and volume["disposal_refusal"]),
            "Missing volume refusal",
        )
    elif case == "history":
        (history,) = rows
        _require(
            history["case"] == case
            and history["trace"] == "repaired"
            and history["locator"] == "refused"
            and history["retry"] == "unchanged"
            and history["recapture"] == "resolved"
            and all(history[key] for key in ("workspace", "attempt", "attachment"))
            and len({history[key] for key in ("selected", "applied", "successor") if history[key]}) == 3,
            "Missing detached repair, locator or recapture evidence",
        )
    elif case == "checkout-controls":
        repairs = [row for row in rows if row.get("case") == "configuration-repair"]
        _require(
            [row["phase"] for row in repairs] == ["initial", "restored"]
            and all(
                row["verdict"] == "outstanding"
                and row["checkpoint"]
                and row["run"]
                and row["repeat_writes"] == 0
                and row["receipts_unchanged"] is True
                for row in repairs
            ),
            "Missing configuration recovery evidence",
        )
        _require(
            any(
                row.get("case") == "binding-obligation" and row["result"] == "refused" and row["restore"] == "blocked"
                for row in rows
            ),
            "Missing binding refusal",
        )
        _require(
            any(
                row.get("case") == "checkout-inspection"
                and row["partial_commit"] == "clean"
                and row["inactive_mtime"] == "unchanged"
                and row["index"] == "unchanged"
                and all(row[key] == "refused" for key in ("import", "intent", "mode_drift"))
                for row in rows
            ),
            "Missing checkout refusal evidence",
        )
        _require(
            [r["fault"] for r in rows if r.get("case") == "marker" and r["retirement"] == "refused"]
            == ["missing", "copied"],
            "Missing marker refusal evidence",
        )
        reasons = [row["reason"] for row in rows if row.get("case") == "retired"]
        _require(reasons == ["unused"] * 5 + ["lost"], "Incomplete retirement coverage")
        _require(
            any(
                row.get("successor") == "pushed"
                and all(row[key] == "refused" for key in ("drift", "occupied", "reversion"))
                for row in rows
            ),
            "Missing local creation or drift evidence",
        )
    else:
        raise ValueError(case)
    return rows


def _consumer(root: Path, archive: Path, client: str, host: dict) -> None:
    _require(not root.is_relative_to(ROOT), "Consumer directory is inside the source checkout")
    tag = {
        "host": host,
        "client": client,
        "archive": archive.name,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    started = time.monotonic()
    python = _install(root, archive, client)
    _emit(case="installation", **tag, seconds=round(time.monotonic() - started, 3))

    layers = root / "layers"
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    env.update(SHEPHERD_INTERPRETER_LAYERS=str(layers), GIT_CONFIG_NOSYSTEM="1")
    for key in ("HOME", "VCS_CORE_HOME", "VCS_CORE_CACHE_HOME", "TMPDIR"):
        directory = root / key.lower()
        directory.mkdir(mode=0o700)
        env[key] = str(directory)
    sentinel = Path(env["HOME"]) / ".vcs-core"
    subprocess.run(
        [
            python,
            "-I",
            "-c",
            """
import importlib.util, platform, pygit2, sys
assert sys.flags.isolated and __debug__ and sys.prefix != sys.base_prefix
assert platform.python_implementation() == "CPython"
assert platform.python_version().startswith(sys.argv[1] + ".")
assert platform.machine() == sys.argv[2]
assert importlib.util.find_spec("psutil") is None
print(platform.python_version(), pygit2.LIBGIT2_VERSION)
""",
            client,
            host["architecture"],
        ],
        cwd=root,
        env=env,
        check=True,
        timeout=60,
    )

    def check(case: str, *command: str | Path, receipt: bool = False) -> str:
        start = time.monotonic()
        print(f"Running {case} for Python {client} with {archive.name}", flush=True)
        result = subprocess.run(
            command, cwd=root, env=env, check=True, text=True, timeout=1200, stdout=subprocess.PIPE if receipt else None
        )
        _require(not sentinel.exists() and not sentinel.is_symlink(), "Client escaped its private data home")
        _emit(case=case, **tag, seconds=round(time.monotonic() - start, 3))
        return result.stdout or ""

    smoke = HERE / "smoke.py"
    check("portable", python, "-I", smoke, "--help-fixture", HELP)
    check("continuation-default", python, "-I", STORY)
    check("continuation-copy", python, "-I", STORY, "--backend", "copy")
    backend = "auto" if archive.suffix == ".whl" else "copy"
    output = check(
        "combined-restore", python, "-I", TESTING / "installed_workspace_restore.py", "--backend", backend, receipt=True
    )
    _emit(case="restore-evidence", **tag, **_restore_result(output, backend=backend))
    if _targeted(client, archive):
        targeted = {
            "checkout-controls": HERE / "checkout_controls.py",
            "ownership": TESTING / "installed_workspace_ownership.py",
            "history": HERE / "history_controls.py",
        }
        if host["os"] == "Darwin":
            targeted["volume-unavailable"] = TESTING / "installed_workspace_volumes.py"
        for case, path in targeted.items():
            results = check(case, python, "-I", path, receipt=True)
            _emit(case=f"{case}-evidence", **tag, results=_target_evidence(case, results))
    _require(not layers.exists(), "Portable checks unexpectedly installed a worker")
    if host["architecture"] in {"arm64", "aarch64"}:
        check("runtime", python.with_name("shepherd"), "runtime", "install")
        check("prepared", python, "-I", smoke, "--prepared")
        check("prepared-continuation-default", python, "-I", STORY, "--prepared")
        check("prepared-continuation-copy", python, "-I", STORY, "--prepared", "--backend", "copy")
        if _targeted(client, archive):
            check("settlement-recovery", python, "-I", TESTING / "installed_settlement_recovery.py")
    if client == "3.12":
        extra = _install(root, archive, client, extras=True)
        check("extras", extra, "-I", smoke, "--extras")
    _require(hashlib.sha256(archive.read_bytes()).hexdigest() == tag["sha256"], "Archive changed during qualification")
    _emit(case="consumer-complete", **tag, seconds=round(time.monotonic() - started, 3))


def main() -> None:
    """Fail the current job on the first absent scenario, host capability or consumer failure."""
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("filesystems")
    consumers = actions.add_parser("consumers")
    consumers.add_argument("pair", type=Path)
    consumers.add_argument("clients", nargs="+", choices=MINORS)
    args = parser.parse_args()
    _require(sys.flags.isolated and __debug__, "Require python -I with assertions enabled")
    host = _host()
    if args.action == "filesystems":
        _filesystems(host)
        return
    for client in args.clients:
        for archive in _archives(args.pair.resolve(strict=True)):
            with tempfile.TemporaryDirectory(prefix="shepherd-install-") as directory:
                _consumer(Path(directory).resolve(), archive, client, host)


if __name__ == "__main__":
    main()
