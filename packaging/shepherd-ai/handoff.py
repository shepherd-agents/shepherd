# ruff: noqa: INP001 - standalone release script run in isolated mode
"""Describe and verify an exact shepherd-ai release pair without importing the project.

The build emits a candidate manifest. A reviewer independently checks those bytes and
records the manifest digest in the protected pypi environment. The fetch step checks
GitHub metadata and the archive before extracting exactly two verified regular files.
This module has no upload capability. Run it with python3 -I from the repository root.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import tomllib

REPO = "shepherd-agents/shepherd"
WORKFLOW = ".github/workflows/release-build.yml"
PROJECT = Path("shepherd/packages/meta/pyproject.toml")
BUILDER = Path("packaging/shepherd-ai/build.py")
VERIFIER = Path("packaging/shepherd-ai/handoff.py")
DIST = Path("dist")
SCHEMA = "shepherd-ai.release.v1"
SHA256 = re.compile("[a-f0-9]{64}")
JSON = dict[str, Any]


def require(condition: bool, message: str) -> None:
    """Raise on a failed check even when Python assertions are disabled."""
    if not condition:
        raise ValueError(message)


def version() -> str:
    """Use the release commit's canonical final version in both workflows."""
    value = tomllib.loads(PROJECT.read_text())["project"]["version"]
    require(bool(re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", value, re.ASCII)), "expected X.Y.Z")
    return value


def names(release: str) -> set[str]:
    """Return the two allowed distribution filenames."""
    return {f"shepherd_ai-{release}-py3-none-any.whl", f"shepherd_ai-{release}.tar.gz"}


def digest(data: bytes) -> str:
    """Compute a lowercase SHA-256 hex digest."""
    return hashlib.sha256(data).hexdigest()


def record(path: Path) -> JSON:
    """Record bytes and size only for a standalone regular file."""
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0, f"invalid file {path}")
    return {"size": info.st_size, "sha256": digest(path.read_bytes())}


def inventory(directory: Path, release: str) -> JSON:
    """Check the complete distribution directory, including hidden entries."""
    require(not directory.is_symlink() and directory.is_dir(), "expected a real distribution directory")
    require({entry.name for entry in directory.iterdir()} == names(release), "unexpected distribution set")
    return {name: record(directory / name) for name in names(release)}


def source() -> JSON:
    """Bind the manifest to the checkout and its exact release tooling."""
    require(os.environ["GITHUB_REPOSITORY"] == REPO, "unexpected repository")
    commit = os.environ["GITHUB_SHA"]
    require(bool(re.fullmatch("[0-9a-f]{40}", commit)), "expected a full commit SHA")
    return {
        "schema": SCHEMA,
        "repository": REPO,
        "workflow": WORKFLOW,
        "commit": commit,
        "version": version(),
        "builder_sha256": record(BUILDER)["sha256"],
        "verifier_sha256": record(VERIFIER)["sha256"],
    }


def describe() -> JSON:
    """Record the build output, run attempt and immutable artifact identity."""
    require(os.environ["GITHUB_REF"] == "refs/heads/main", "build from main")
    return {
        **source(),
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "artifact_id": int(os.environ["ARTIFACT_ID"]),
        "archive_sha256": os.environ["ARCHIVE_SHA256"],
        "files": inventory(DIST, version()),
    }


def manifest_text(packet: JSON) -> str:
    """Serialize the manifest in its single approved representation."""
    return json.dumps(packet, sort_keys=True, separators=(",", ":"), allow_nan=False)


def validate(packet: JSON) -> str:
    """Verify the exact schema and checkout. Return the digest for independent approval."""
    expected = source()
    require(
        set(packet) == expected.keys() | {"run_id", "attempt", "artifact_id", "archive_sha256", "files"},
        "invalid manifest fields",
    )
    for key, value in expected.items():
        require(packet[key] == value, f"unexpected {key}")
    for key in ("run_id", "attempt", "artifact_id"):
        require(type(packet[key]) is int and packet[key] > 0, f"invalid {key}")
    require(bool(SHA256.fullmatch(packet["archive_sha256"])), "invalid archive digest")
    files = packet["files"]
    require(type(files) is dict and set(files) == names(expected["version"]), "invalid release filenames")
    for details in files.values():
        require(set(details) == {"size", "sha256"}, "invalid file record")
        require(type(details["size"]) is int and details["size"] > 0, "invalid file size")
        require(bool(SHA256.fullmatch(details["sha256"])), "invalid file digest")
    return digest(manifest_text(packet).encode())


def api(path: str) -> bytes:
    """Use only numeric IDs, checked versions and fixed paths against the canonical repository."""
    return subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"], timeout=120)


def metadata(path: str) -> JSON:
    """Read JSON from the GitHub API."""
    return json.loads(api(path))


def check_tag(packet: JSON) -> None:
    """Require the live release tag to resolve to the approved commit."""
    tag = f"v{packet['version']}"
    require(os.environ["GITHUB_REF"] == f"refs/tags/{tag}", "dispatch on the approved release tag")
    reference = metadata(f"git/ref/tags/{tag}")
    require(reference["ref"] == f"refs/tags/{tag}", "unexpected tag")
    target = reference["object"]
    if target["type"] == "tag":
        require(bool(re.fullmatch("[0-9a-f]{40}", target["sha"])), "invalid annotated tag")
        annotated = metadata("git/tags/" + target["sha"])
        require(annotated["tag"] == tag, "unexpected annotated tag")
        target = annotated["object"]
    require(target["type"] == "commit" and target["sha"] == packet["commit"], "tag does not identify the build")


def check_origin(packet: JSON) -> None:
    """Match the artifact to a successful manual build from the canonical main branch."""
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    workflow = metadata("actions/workflows/release-build.yml")
    require(workflow["path"] == WORKFLOW, "unexpected builder workflow")
    run = metadata(f"actions/runs/{packet['run_id']}")
    for field in ("repository", "head_repository"):
        require(run[field]["full_name"] == REPO and run[field]["id"] == repo_id, "unexpected build repository")
    require(run["workflow_id"] == workflow["id"], "unexpected workflow ID")
    require(run["path"] in (WORKFLOW, WORKFLOW + "@main", WORKFLOW + "@refs/heads/main"), "unexpected workflow path")
    require(run["event"] == "workflow_dispatch" and run["head_branch"] == "main", "unexpected build trigger")
    require(run["id"] == packet["run_id"] and run["run_attempt"] == packet["attempt"], "wrong build attempt")
    require(run["head_sha"] == packet["commit"], "wrong build commit")
    require(run["status"] == "completed" and run["conclusion"] == "success", "build did not succeed")
    artifact = metadata(f"actions/artifacts/{packet['artifact_id']}")
    name = f"shepherd-ai-{packet['run_id']}-{packet['attempt']}"
    require(artifact["id"] == packet["artifact_id"] and artifact["name"] == name, "wrong artifact")
    require(
        artifact["expired"] is False and artifact["digest"] == "sha256:" + packet["archive_sha256"],
        "expired artifact or wrong archive digest",
    )
    owner = artifact["workflow_run"]
    require(
        owner["id"] == run["id"] and owner["head_sha"] == run["head_sha"] and owner["head_branch"] == "main",
        "artifact from a different run",
    )
    require(owner["repository_id"] == repo_id == owner["head_repository_id"], "artifact from a different repository")


def unpack(packet: JSON, data: bytes, destination: Path) -> None:
    """Validate raw zip entries before writing to a private staging directory."""
    require(digest(data) == packet["archive_sha256"], "archive digest mismatch")
    require(not destination.exists() and not destination.is_symlink(), "distribution destination already exists")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp, zipfile.ZipFile(io.BytesIO(data)) as archive:
        stage = Path(temp) / "payload"
        stage.mkdir(mode=0o700)
        members = archive.infolist()
        files = packet["files"]
        require(
            len(members) == 2 and {entry.orig_filename for entry in members} == set(files), "unexpected zip members"
        )
        for entry in members:
            details = files[entry.filename]
            require(stat.S_ISREG(entry.external_attr >> 16), "expected a regular archive member")
            require(entry.file_size == details["size"], "wrong member size")
            body = archive.read(entry)
            require(digest(body) == details["sha256"], "wrong member digest")
            (stage / entry.filename).write_bytes(body)
        require(inventory(stage, packet["version"]) == files, "staged pair differs")
        stage.rename(destination)


def receive(raw: str, *, publish: bool) -> None:
    """Verify the requested pair without building or executing its contents."""
    packet = json.loads(raw)
    require(manifest_text(packet) == raw, "supply the exact canonical build manifest")
    approval = validate(packet)
    if publish:
        require(approval == os.environ.get("APPROVED_SHA256"), "missing or incorrect independent release approval")
    if publish or os.environ["GITHUB_REF"] != "refs/heads/main":
        check_tag(packet)
    check_origin(packet)
    unpack(packet, api(f"actions/artifacts/{packet['artifact_id']}/zip"), DIST)
    print(f"Verified {packet['version']} at {packet['commit']} with manifest SHA-256 {approval}")


def main(command: str) -> None:
    """Handle one candidate or verification command."""
    if command == "version":
        print(version())
    elif command == "inspect":
        print(manifest_text(inventory(DIST, version())))
    elif command == "describe":
        packet = describe()
        fingerprint = validate(packet)
        print(f"Candidate manifest SHA-256: {fingerprint}\n\n```json\n{manifest_text(packet)}\n```")
    elif command in {"rehearse", "release"}:
        receive(os.environ["MANIFEST"], publish=command == "release")
    else:
        raise ValueError("expected version, inspect, describe, rehearse or release")


if __name__ == "__main__":
    main(sys.argv[1])
