from __future__ import annotations

from dataclasses import replace

import pytest
from vcs_core.file_images import capture_file_image
from vcs_core.runtime_api import VcsCore

from shepherd_dialect.workspace_control import registration_host


def test_registration_host_is_assembled_once_and_reopened_without_reassembly(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / ".vcscore").mkdir(parents=True)
    calls = []

    def capture(destination):
        calls.append(destination)
        for path in (
            "runtime/bin",
            "worker",
            "packages",
            "task",
            "runtime/lib/python3.12/lib-dynload",
        ):
            (destination / path).mkdir(parents=True, exist_ok=True)
        (destination / "runtime/bin/python3.12").write_bytes(b"python")
        (destination / "worker/declaration_worker.py").write_text("pass\n")
        return capture_file_image(destination)

    monkeypatch.setattr(registration_host, "assemble_preparation_runtime", capture)
    monkeypatch.setattr(
        registration_host,
        "runtime_platform",
        lambda: {"system_profile": "macos-cpython312-nochild.v2"},
    )

    host, image = registration_host.provision_registration_host(workspace)
    assert image.manifest.ref == host.bootstrap.runtime_image
    assert len(calls) == 1
    reopened, reopened_image = registration_host.provision_registration_host(workspace)
    assert reopened.bootstrap.to_json() == host.bootstrap.to_json()
    assert reopened_image.manifest.ref == image.manifest.ref
    assert len(calls) == 1

    core = VcsCore(str(workspace), substrates=[])
    registration_host.configure_registration_core(core, reopened)
    registration_host.configure_registration_core(core, reopened)
    with pytest.raises(PermissionError, match="already configured"):
        core.configure_registration_preparation(
            replace(reopened.publication, control_root=workspace / "other"),
            replace(reopened.bootstrap, control_root=workspace / "other"),
        )


def test_registration_host_refuses_changed_or_missing_runtime_bytes(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / ".vcscore").mkdir(parents=True)

    def capture(destination):
        (destination / "runtime/bin").mkdir(parents=True)
        (destination / "worker").mkdir()
        (destination / "packages").mkdir()
        (destination / "task").mkdir()
        (destination / "runtime/lib/python3.12/lib-dynload").mkdir(parents=True)
        (destination / "runtime/bin/python3.12").write_bytes(b"python")
        (destination / "worker/declaration_worker.py").write_text("pass\n")
        return capture_file_image(destination)

    monkeypatch.setattr(registration_host, "assemble_preparation_runtime", capture)
    monkeypatch.setattr(
        registration_host,
        "runtime_platform",
        lambda: {"system_profile": "macos-cpython312-nochild.v2"},
    )
    host, _image = registration_host.provision_registration_host(workspace)
    (host.runtime_root / "worker/declaration_worker.py").write_text("changed\n")
    with pytest.raises(PermissionError, match="bytes changed"):
        host.captured_runtime()
