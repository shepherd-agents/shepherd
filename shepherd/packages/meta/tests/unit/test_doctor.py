"""`shepherd doctor claude` honesty checks.

The offline `claude-auth` check must predict a working jailed run rather than
report "a credential blob is readable": an expired subscription login is a hard
fail, and `--probe` appends the authoritative, network-reaching verdict.
"""

from __future__ import annotations

import importlib
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
import shepherd_dialect
from shepherd_dialect.providers import ClaudeAuthStatus

# `from shepherd.cli import doctor` (and `import shepherd.cli.doctor as ...`) both
# resolve to the click Group the package re-exports, not the module — reach the
# real module through the import system.
doctor_module = importlib.import_module("shepherd.cli.doctor")


def _find(checks, name):
    return next(c for c in checks if c["name"] == name)


@pytest.mark.parametrize("verified", [True, False])
def test_preinit_doctor_checks_optional_seatbelt_guard(tmp_path, monkeypatch, verified):
    import json
    import sys

    from click.testing import CliRunner
    from shepherd.cli import main

    user = tmp_path / "user"
    project = tmp_path / "project"
    user.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.delenv("VCS_CORE_HOME", raising=False)
    monkeypatch.chdir(project)
    monkeypatch.setattr(doctor_module, "sys", SimpleNamespace(platform="darwin", version_info=sys.version_info))
    calls = []

    def probe():
        calls.append(True)
        return verified

    monkeypatch.setattr(shepherd_dialect, "native_jail_available", probe)
    result = CliRunner().invoke(main, ["doctor", "--json"])
    assert result.exit_code == 1  # Setup is still required.
    checks = json.loads(result.output)["checks"]
    assert _find(checks, "vcscore")["ok"] is False
    assert _find(checks, "vcscore")["detail"] == "run `shepherd init`"
    guard = _find(checks, "private-storage-read-guard")
    assert calls == [True]
    assert guard["ok"] is verified
    assert guard["required"] is False
    assert not (user / ".vcs-core").exists()


def test_claude_check_hard_fails_on_expired_login(monkeypatch) -> None:
    monkeypatch.setattr(shepherd_dialect, "native_jail_available", lambda: True)
    monkeypatch.setattr(
        shepherd_dialect,
        "claude_auth_status",
        lambda: ClaudeAuthStatus("subscription_login", False, "access token is expired"),
    )
    monkeypatch.setattr(doctor_module.shutil, "which", lambda cmd: "/fake/claude")

    checks = doctor_module._claude_checks()

    auth = _find(checks, "claude-auth")
    assert auth["ok"] is False
    assert "expired" in auth["detail"]
    # no probe unless explicitly requested
    assert all(c["name"] != "claude-auth-probe" for c in checks)


def test_claude_check_valid_login_is_green_but_unverified(monkeypatch) -> None:
    monkeypatch.setattr(shepherd_dialect, "native_jail_available", lambda: True)
    monkeypatch.setattr(
        shepherd_dialect,
        "claude_auth_status",
        lambda: ClaudeAuthStatus("subscription_login", True, "found, not verified — run ... --probe"),
    )
    monkeypatch.setattr(doctor_module.shutil, "which", lambda cmd: "/fake/claude")

    auth = _find(doctor_module._claude_checks(), "claude-auth")
    assert auth["ok"] is True
    assert "not verified" in auth["detail"]


def test_probe_flag_appends_authoritative_verdict(monkeypatch) -> None:
    monkeypatch.setattr(shepherd_dialect, "native_jail_available", lambda: True)
    monkeypatch.setattr(
        shepherd_dialect,
        "claude_auth_status",
        lambda: ClaudeAuthStatus("subscription_login", True, "found, not verified"),
    )
    monkeypatch.setattr(shepherd_dialect, "probe_claude_auth", lambda: (False, "Not logged in · Please run /login"))
    monkeypatch.setattr(doctor_module.shutil, "which", lambda cmd: "/fake/claude")

    checks = doctor_module._claude_checks(probe=True)

    probe = _find(checks, "claude-auth-probe")
    assert probe["ok"] is False
    assert "Not logged in" in probe["detail"]


def test_probe_flag_skips_cleanly_without_cli(monkeypatch) -> None:
    monkeypatch.setattr(shepherd_dialect, "native_jail_available", lambda: True)
    monkeypatch.setattr(
        shepherd_dialect,
        "claude_auth_status",
        lambda: ClaudeAuthStatus(None, False, "no credentials"),
    )
    monkeypatch.setattr(doctor_module.shutil, "which", lambda cmd: None)

    checks = doctor_module._claude_checks(probe=True)

    probe = _find(checks, "claude-auth-probe")
    assert probe["ok"] is False
    assert "skipped" in probe["detail"]


def test_unavailable_host_never_reaches_the_installer(tmp_path, monkeypatch):
    """Both commands use the same eligibility check before the layer or network."""
    import json

    from click.testing import CliRunner
    from shepherd.cli import main
    from shepherd_dialect.workspace_control import runtime_readiness as readiness
    from shepherd_dialect.workspace_control import runtime_release

    monkeypatch.chdir(tmp_path)
    called = []
    monkeypatch.setattr(runtime_release, "install_interpreter_layer", lambda *_args: called.append("install"))
    monkeypatch.setattr(readiness, "verify_interpreter_layer", lambda: called.append("verify"))
    monkeypatch.setattr(shepherd_dialect, "probe_claude_auth", lambda: called.append("probe"))
    monkeypatch.setattr(shepherd_dialect, "claude_auth_status", lambda: called.append("credentials"))

    def unsupported():
        raise RuntimeError("no pinned interpreter release")

    monkeypatch.setattr(readiness, "runtime_platform", unsupported)
    runner = CliRunner()
    result = runner.invoke(main, ["runtime", "install"])
    assert result.exit_code == 1
    assert "CPython 3.12" in result.output
    result = runner.invoke(main, ["doctor", "python", "--json"])
    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report["workflow"] == "prepared-python"
    assert not report["ok"]
    checks = report["checks"]
    assert _find(checks, "prepared-host")["status"] == "failed"
    for name in ("interpreter-layer", "runtime-packages", "runtime-assembly", "confined-imports"):
        assert _find(checks, name)["status"] == "untested"
        assert _find(checks, name)["ok"] is None
    human = runner.invoke(main, ["doctor", "python"])
    assert "untested" in human.output
    assert "no pinned interpreter release" in human.output
    assert not called


def test_privileged_linux_cannot_download(monkeypatch):
    from click.testing import CliRunner
    from shepherd.cli import main
    from shepherd_dialect.workspace_control import runtime_readiness as readiness
    from shepherd_dialect.workspace_control import runtime_release

    calls = []
    monkeypatch.setattr(runtime_release, "install_interpreter_layer", lambda *_args: calls.append("install"))
    facts = {"system_profile": readiness.LINUX_PROFILE, "abi": "cpython-312-aarch64-linux-gnu"}
    monkeypatch.setattr(readiness, "runtime_platform", lambda: facts)
    monkeypatch.setattr(readiness, "preparation_profile_available", lambda _profile: False)
    runner = CliRunner()
    denied = runner.invoke(main, ["runtime", "install"])
    assert denied.exit_code == 1
    assert "Landlock ABI 7+" in denied.output
    assert "non-root" in denied.output
    doctor = runner.invoke(main, ["doctor", "python"])
    assert doctor.exit_code == 1
    assert "Landlock ABI 7+" in doctor.output
    assert "Linux 6.15" in doctor.output
    assert not calls


def test_existing_workspace_requires_its_own_healthy_image(monkeypatch, tmp_path):

    from shepherd_dialect.workspace_control import ShepherdWorkspace, registration_host

    class ChangedImage:
        def captured_runtime(self):
            raise PermissionError("persisted registration runtime bytes changed")

    monkeypatch.setattr(ShepherdWorkspace, "discover", lambda *_args, **_kwargs: nullcontext(_workspace()))
    monkeypatch.setattr(registration_host, "load_registration_host", lambda _root: ChangedImage())
    assert doctor_module._workspace_activation_check(tmp_path, backend="auto")["ok"]
    check = doctor_module._workspace_image_check(tmp_path)
    assert check["status"] == "failed"
    assert "persisted registration runtime bytes changed" in check["detail"]
    assert "fresh directory" in check["detail"]


def _workspace(blocker=None):
    return SimpleNamespace(
        tasks=SimpleNamespace(list=lambda: ()),
        git_repo=lambda: object(),
        mg=SimpleNamespace(
            workspace_id=None,
            query_readiness=lambda request: SimpleNamespace(
                allowed=request.command == "shepherd.run" and blocker != "journal"
            ),
            list_workspace_authority_pending=lambda: ("publication",) if blocker == "publication" else (),
            list_authority_settlement_pending=lambda: ("apply",) if blocker == "apply" else (),
            list_orphaned_scope_refs=lambda: ("scope",) if blocker == "scope" else (),
            list_orphaned_operations=lambda: ("operation",) if blocker == "operation" else (),
        ),
    )


@pytest.mark.parametrize("blocker", ["publication", "apply", "scope", "operation", "journal"])
def test_unresolved_operation_prevents_readiness(monkeypatch, tmp_path, blocker):
    from shepherd_dialect.workspace_control import ShepherdWorkspace

    monkeypatch.setattr(ShepherdWorkspace, "discover", lambda *_args, **_kwargs: nullcontext(_workspace(blocker)))
    check = doctor_module._workspace_activation_check(tmp_path, backend="auto")
    assert check["status"] == "failed"
    assert "shepherd run repair --seal" in check["detail"]


def test_doctor_reports_unreadable_declaration_ledger(monkeypatch, tmp_path):
    from shepherd_dialect.workspace_control import ShepherdWorkspace

    workspace = _workspace()

    def unreadable():
        raise ValueError("unsupported ledger epoch")

    workspace.tasks.list = unreadable
    monkeypatch.setattr(ShepherdWorkspace, "discover", lambda *_args, **_kwargs: nullcontext(workspace))
    check = doctor_module._workspace_activation_check(tmp_path, backend="auto")
    assert check["status"] == "failed"
    assert "unsupported ledger epoch" in check["detail"]
