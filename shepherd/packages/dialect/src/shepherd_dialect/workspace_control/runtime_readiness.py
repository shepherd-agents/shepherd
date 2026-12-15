"""Offline checks for the prepared quickstart. Only an explicit install can fetch."""

from __future__ import annotations

import os
import sysconfig
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core.runtime_api import preparation_profile_available, run_readiness_allowed

from shepherd_dialect.workspace_control._runtime_primer import prime_prepared_runtime
from shepherd_dialect.workspace_control.preparation_runtime import _assemble, runtime_platform
from shepherd_dialect.workspace_control.prepared_admin import LINUX_PROFILE
from shepherd_dialect.workspace_control.runtime_release import INSTALL_HINT, verify_interpreter_layer

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control import ShepherdWorkspace


def workspace_run_ready(workspace: ShepherdWorkspace) -> bool:
    """Inspect the run admission projection and pending recovery before reporting readiness."""
    core = workspace.mg
    return run_readiness_allowed(core) and not (
        core.list_workspace_authority_pending()
        or core.list_authority_settlement_pending()
        or core.list_orphaned_scope_refs()
        or core.list_orphaned_operations()
    )


HOST_HINT = "Use CPython 3.12 on macOS ARM64 or an eligible Linux ARM64 host."
_REMEDIES = {
    "prepared-host": HOST_HINT,
    "interpreter-layer": INSTALL_HINT,
    "runtime-scratch": "Check the permissions and free space in your temporary directory.",
    "runtime-packages": "Reinstall shepherd-ai and its dependencies in a clean CPython 3.12 environment.",
    "runtime-assembly": "Check disk space and the host runtime libraries and CA bundle.",
    "confined-imports": "Check native confinement and execution permissions in this environment.",
}


@dataclass(frozen=True)
class RuntimeCheck:
    """An untested prerequisite has no observed result."""

    name: str
    ok: bool | None
    detail: str


def require_prepared_host() -> dict[str, str]:
    """Check eligibility before downloading an archive. Only the primer tests a real launch."""
    facts = runtime_platform()
    abi = sysconfig.get_config_var("SOABI")
    if abi != facts["abi"]:
        raise RuntimeError(f"host ABI {abi!r} differs from the required {facts['abi']!r}")
    profile = facts["system_profile"]
    if not preparation_profile_available(profile):
        if profile == LINUX_PROFILE:
            raise RuntimeError(
                "Linux preparation requires Landlock ABI 7+ (introduced in upstream Linux 6.15) "
                "and a non-root user with no active capabilities"
            )
        raise RuntimeError("macOS preparation requires the Seatbelt sandbox-exec launcher")
    return facts


def prepared_runtime_checks() -> tuple[RuntimeCheck, ...]:
    """Verify every source and run the normal confined primer in private, disposable storage.

    This does not open a workspace, submit a declaration, grant authority or reach a provider.
    The normal registration path still performs its own assembly and execution checks.
    """
    details: dict[str, str] = {}
    current = "prepared-host"

    def start(stage: str) -> None:
        nonlocal current
        if stage == "runtime-assembly":
            details["runtime-packages"] = "copied selected packages and verified installed RECORD entries"
        current = stage

    try:
        facts = require_prepared_host()
        profile = facts["system_profile"]
        details[current] = f"{facts['abi']} ({profile})"
        start("interpreter-layer")
        verify_interpreter_layer()
        details[current] = f"verified CPython {facts['python_version']}"
        start("runtime-scratch")
        with tempfile.TemporaryDirectory(prefix="shepherd-doctor-") as temp:
            scratch = Path(temp)
            info = scratch.lstat()
            if scratch.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError("runtime scratch directory must be private and owned by the current user")
            details[current] = "private scratch directory"
            image = scratch.resolve(strict=True) / "image"
            _assemble(image, facts, start)
            details[current] = "assembled runtime and declaration worker"
            start("confined-imports")
            prime_prepared_runtime(image, profile)
            details[current] = f"loaded runtime imports under {profile}"
            start("runtime-scratch")
        details[current] = "removed private scratch directory"
    except Exception as exc:  # noqa: BLE001 - diagnostics must also report unexpected host failures
        reason = str(exc) or type(exc).__name__
        remedy = _REMEDIES[current]
        if remedy not in reason:
            reason = f"{reason}. {remedy}"
        return tuple(
            RuntimeCheck(name, False, reason)
            if name == current
            else RuntimeCheck(name, True, details[name])
            if name in details
            else RuntimeCheck(name, None, f"blocked by {current}")
            for name in _REMEDIES
        )
    return tuple(RuntimeCheck(name, True, details[name]) for name in _REMEDIES)
