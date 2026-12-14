# under-test: vcs_core._preparation_io
"""Real concurrent claim publication and process interruption regressions."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
import vcs_core._preparation_io as journal
from vcs_core.runtime_api import PreparationRequest
from vcs_core.testing import capture_preparation_fixture, stored_preparation_fixture


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "image"
    root.mkdir()
    core, policy, image = stored_preparation_fixture(tmp_path, capture_preparation_fixture(root), attempt_id="same")
    request = PreparationRequest("same", image, "missing", "missing", (".",), ".", {}, b"")
    return core, policy, request


@pytest.mark.parametrize("conflicting", [False, True])
def test_concurrent_claims_publish_only_complete_winner(setup, monkeypatch, conflicting):
    core, policy, first = setup
    second = replace(first, stdin=b"different") if conflicting else first
    rendezvous = threading.Barrier(2)
    link = journal.os.link

    def compete(source, destination):
        # Both complete temporary records exist; neither contender has claimed yet.
        assert not destination.exists()
        with open(source, "rb") as stream:
            assert json.load(stream)["request_digest"] in (first.digest, second.digest)
        rendezvous.wait(timeout=5)
        return link(source, destination)

    monkeypatch.setattr(journal.os, "link", compete)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(core.preparation_capability(policy, req.image.image_request).prepare, req)
            for req in (first, second)
        ]
        results, errors = [], []
        for future in futures:
            try:
                results.append(future.result(timeout=10))
            except ValueError as exc:
                errors.append(str(exc))
    path = policy.staging_root / "claims" / hashlib.sha256(first.attempt_id.encode()).hexdigest()
    winner = json.loads(path.read_bytes())
    assert len(errors) == int(conflicting)
    assert all("identity reused" in error for error in errors)
    assert sum(result.outcome == "refused" for result in results) >= 1
    assert all(result.request_digest == winner["request_digest"] for result in results)
    monkeypatch.setattr(journal.os, "link", link)
    selected = first if winner["request_digest"] == first.digest else second
    assert core.preparation_capability(policy, selected.image.image_request).prepare(selected).outcome == "refused"
    assert list(path.parent.glob(".claim-*")) == []


@pytest.mark.parametrize("after_link", [False, True])
def test_interrupted_claim_creation_never_exposes_partial_bytes(setup, tmp_path, after_link):
    core, policy, request = setup
    ready = tmp_path / "ready"
    script = """import json,os,sys,time
from pathlib import Path
from vcs_core._preparation_io import claim_record
root,ready,after,value=sys.argv[1:]
root=Path(root); root.mkdir(parents=True,exist_ok=True,mode=0o700)
real_link=os.link
def interrupt(source,destination):
    if after == 'yes': real_link(source,destination)
    Path(ready).write_text('paused')
    time.sleep(60)
os.link=interrupt
claim_record(root/'claims'/__import__('hashlib').sha256(b'same').hexdigest(),json.loads(value))
"""
    (policy.staging_root / "claims").mkdir(parents=True, mode=0o700, exist_ok=True)
    policy.staging_root.chmod(0o700)
    value = {"request_digest": request.digest, "residue_ref": request.residue_ref}
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(policy.staging_root),
            str(ready),
            "yes" if after_link else "no",
            json.dumps(value),
        ]
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "child never reached claim publication"
    finally:
        process.kill()
        process.wait(timeout=5)
    cap = core.preparation_capability(policy, request.image.image_request)
    result = cap.prepare(request)
    if after_link:
        assert (result.outcome, result.cleanup.state) == ("supervision_failed", "retry_required")
        assert cap.cleanup(request.residue_ref).state == "retry_required"
        with pytest.raises(ValueError, match="identity reused"):
            cap.prepare(replace(request, stdin=b"different"))
    else:
        assert (result.outcome, result.cleanup.state) == ("refused", "clean")
    path = policy.staging_root / "claims" / hashlib.sha256(request.attempt_id.encode()).hexdigest()
    assert json.loads(path.read_bytes()) == value
    # Interrupted staging is retained but never interpreted as an attempt claim.
    assert len(list(path.parent.glob(".claim-*"))) == 1
