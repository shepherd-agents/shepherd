"""No-upload rehearsal for the protected, two-file publication workflow."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import stat
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("handoff", ROOT / "packaging/shepherd-ai/handoff.py")
assert SPEC
assert SPEC.loader
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)

RUN = "actions/runs/23"
ARTIFACT = "actions/artifacts/29"
WORKFLOW = "actions/workflows/release-build.yml"
TAG = "git/ref/tags/v0.4.0"
COMMIT = "a" * 40
WHEEL = "shepherd_ai-0.4.0-py3-none-any.whl"
SDIST = "shepherd_ai-0.4.0.tar.gz"
FILES = {WHEEL: b"approved wheel", SDIST: b"approved source"}


def _archive(files, *, linked=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            entry = zipfile.ZipInfo(name)
            entry.external_attr = ((stat.S_IFLNK if name == linked else stat.S_IFREG) | 0o644) << 16
            archive.writestr(entry, data)
    return buffer.getvalue()


@pytest.fixture
def build(monkeypatch, tmp_path):
    """Run the real manifest writer with fake Actions metadata and an offline ZIP."""
    monkeypatch.chdir(tmp_path)
    for path in (handoff.VERIFIER, handoff.BUILDER):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / path).read_bytes())
    handoff.PROJECT.parent.mkdir(parents=True)
    handoff.PROJECT.write_text('[project]\nversion = "0.4.0"\n')
    handoff.DIST.mkdir()
    for name, data in FILES.items():
        (handoff.DIST / name).write_bytes(data)
    archive = _archive(FILES)
    variables = {
        "GITHUB_REPOSITORY": handoff.REPO,
        "GITHUB_REPOSITORY_ID": "17",
        "GITHUB_SHA": COMMIT,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ID": "23",
        "GITHUB_RUN_ATTEMPT": "2",
        "ARTIFACT_ID": "29",
        "ARCHIVE_SHA256": handoff.digest(archive),
    }
    for key, value in variables.items():
        monkeypatch.setenv(key, value)
    packet = handoff.describe()
    handoff.DIST.rename("build-output")
    repository = {"full_name": handoff.REPO, "id": 17}
    records = {
        TAG: {"ref": "refs/tags/v0.4.0", "object": {"sha": COMMIT, "type": "commit"}},
        WORKFLOW: {"id": 19, "path": handoff.WORKFLOW},
        RUN: {
            "id": 23,
            "run_attempt": 2,
            "workflow_id": 19,
            "path": handoff.WORKFLOW,
            "head_branch": "main",
            "head_sha": COMMIT,
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "repository": repository,
            "head_repository": repository.copy(),
        },
        ARTIFACT: {
            "id": 29,
            "name": "shepherd-ai-23-2",
            "expired": False,
            "digest": "sha256:" + handoff.digest(archive),
            "workflow_run": {
                "id": 23,
                "head_sha": COMMIT,
                "head_branch": "main",
                "repository_id": 17,
                "head_repository_id": 17,
            },
        },
        ARTIFACT + "/zip": archive,
    }

    def fetch(path):
        result = records[path]
        return result if isinstance(result, bytes) else json.dumps(result).encode()

    monkeypatch.setattr(handoff, "api", fetch)
    monkeypatch.setenv("GITHUB_REF", "refs/tags/v0.4.0")
    monkeypatch.setenv("APPROVED_SHA256", handoff.validate(packet))
    return packet, records


@pytest.mark.parametrize("target", ["main", "lightweight", "annotated"])
def test_exact_pair_survives_independent_download(build, monkeypatch, target):
    """Main may rehearse. Tag checks include both annotated and lightweight releases."""
    packet, records = build
    if target == "main":
        monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
        monkeypatch.delenv("APPROVED_SHA256")
    elif target == "annotated":
        records[TAG]["object"] = {"sha": "b" * 40, "type": "tag"}
        records["git/tags/" + "b" * 40] = {"tag": "v0.4.0", "object": {"type": "commit", "sha": COMMIT}}
    handoff.receive(handoff.manifest_text(packet), publish=target != "main")
    assert {path.name: path.read_bytes() for path in handoff.DIST.iterdir()} == FILES


@pytest.mark.parametrize(
    ("endpoint", "field", "change"),
    [
        (WORKFLOW, "id", 101),
        (WORKFLOW, "path", "other.yml"),
        (RUN, "path", "other.yml"),
        (RUN, "id", 999),
        (RUN, "run_attempt", 3),
        (RUN, "status", "pending"),
        (RUN, "conclusion", "failure"),
        (RUN, "head_sha", "c" * 40),
        (RUN, "head_branch", "other"),
        (RUN, "event", "pull_request"),
        (RUN, "head_repository", {"id": 17, "full_name": "someone/fork"}),
        (RUN, "repository", {"id": 88, "full_name": handoff.REPO}),
        (ARTIFACT, "expired", True),
        (ARTIFACT, "id", 99),
        (ARTIFACT, "name", "unrelated"),
        (ARTIFACT, "digest", "sha256:" + "0" * 64),
        (ARTIFACT, "workflow_run", {"id": 37}),
        (TAG, "object", {"type": "commit", "sha": "b" * 40}),
        (TAG, "ref", "refs/tags/v0.4.1"),
    ],
)
def test_changed_build_metadata_cannot_publish(build, endpoint, field, change):
    """Even matching distribution bytes require the exact source, build, attempt, artifact and tag."""
    packet, records = build
    records[endpoint][field] = change
    with pytest.raises(ValueError, match=r"unexpected|wrong|did not succeed|different|expired|tag"):
        handoff.receive(handoff.manifest_text(packet), publish=True)
    assert not handoff.DIST.exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", "0.4.1"),
        ("schema", "future"),
        ("artifact_id", True),
        ("commit", "b" * 40),
        ("builder_sha256", "0" * 64),
        ("verifier_sha256", "1" * 64),
        ("files", {}),
        ("extra", ""),
    ],
)
def test_changed_manifest_refused(build, field, value):
    """The reviewed schema, file names, version, sources and identities are mandatory."""
    packet, _records = build
    packet[field] = value
    with pytest.raises(ValueError, match=r"unexpected|invalid"):
        handoff.receive(handoff.manifest_text(packet), publish=True)
    assert not handoff.DIST.exists()


@pytest.mark.parametrize("fault", ["approval", "missing", "tag", "repository", "manifest", "archive", "existing"])
def test_release_requires_separate_approval_and_clean_destination(build, monkeypatch, fault):
    """No packet from the build itself can authorize publication."""
    packet, records = build
    raw = handoff.manifest_text(packet)
    if fault == "approval":
        monkeypatch.setenv("APPROVED_SHA256", "0" * 64)
    elif fault == "missing":
        monkeypatch.delenv("APPROVED_SHA256")
    elif fault == "tag":
        monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    elif fault == "repository":
        monkeypatch.setenv("GITHUB_REPOSITORY", "someone/fork")
    elif fault == "manifest":
        raw += " "
    elif fault == "archive":
        records[ARTIFACT + "/zip"] += b"unexpected"
    elif fault == "existing":
        handoff.DIST.symlink_to("build-output", target_is_directory=True)
    with pytest.raises(ValueError, match=r"approval|tag|repository|canonical|digest|already exists"):
        handoff.receive(raw, publish=True)
    assert not handoff.DIST.exists() or handoff.DIST.is_symlink()


@pytest.mark.parametrize("fault", ["wheel", "sdist", "missing", "extra", "renamed", "symlink", "escape"])
def test_archive_digest_alone_cannot_admit_an_invalid_payload(build, fault):
    """A valid archive hash cannot substitute for exact individual files, names and types."""
    packet, _records = build
    files = FILES.copy()
    if fault == "wheel":
        files[WHEEL] = b"X" * len(files[WHEEL])
    elif fault == "sdist":
        files[SDIST] = b"X" * len(files[SDIST])
    elif fault == "missing":
        files.pop(SDIST)
    elif fault == "extra":
        files[".hidden"] = b"extra"
    elif fault in {"renamed", "escape"}:
        files["renamed" if fault == "renamed" else "../escape"] = files.pop(WHEEL)
    archive = _archive(files, linked=SDIST if fault == "symlink" else None)
    packet["archive_sha256"] = handoff.digest(archive)
    with pytest.raises(ValueError, match="member"):
        handoff.unpack(packet, archive, handoff.DIST)
    assert not handoff.DIST.exists()
    assert not Path("escape").exists()


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_build_refuses_linked_source_files(build, link):
    """Reject links before the artifact action can flatten them."""
    packet, _records = build
    wheel = Path("build-output") / WHEEL
    original = wheel.rename("original")
    if link == "hard":
        wheel.hardlink_to(original)
    else:
        wheel.symlink_to(original.resolve())
    with pytest.raises(ValueError, match="invalid file"):
        handoff.inventory(wheel.parent, packet["version"])


def test_only_protected_publisher_has_oidc():
    """Pin actions and keep build machinery out of the publishing job."""
    build_config = yaml.safe_load((ROOT / handoff.WORKFLOW).read_text())
    release_config = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    for config in (build_config, release_config):
        assert config["permissions"] == {}
        for name, job in config["jobs"].items():
            for step in job["steps"]:
                if "uses" in step:
                    assert re.fullmatch(r"[a-zA-Z0-9_./-]+@[0-9a-f]{40}", step["uses"])
                if name != "pypi":
                    assert "id-token" not in job["permissions"]
                    assert "pypi-publish" not in step.get("uses", "")
    uploader = release_config["jobs"]["pypi"]
    assert uploader["environment"] == "pypi"
    assert uploader["permissions"]["id-token"] == "write"
    assert uploader["needs"] == "verify"
    assert "inputs.publish" in uploader["if"]
    assert "build.py --version" not in str(release_config)
    assert "SHEPHERD_RELEASE_SHA256" in str(uploader)
    assert "handoff.py release" in uploader["steps"][-2]["run"]
    assert "pypi-publish" in uploader["steps"][-1]["uses"]
