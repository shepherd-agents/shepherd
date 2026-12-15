"""Persisted host configuration for ordinary prepared task registration."""

from __future__ import annotations

import fcntl
import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from vcs_core.file_images import CapturedFileImage, FileImageRef, capture_file_image, remove_host_tree
from vcs_core.runtime_api import BindingPublicationPolicy, PreparationBootstrapPolicy, PreparationLimits, VcsCore

from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.preparation_runtime import (
    BOOTSTRAP,
    IMPORT_PATHS,
    INTERPRETER,
    assemble_preparation_runtime,
    runtime_platform,
)

_CONFIG_SCHEMA = "shepherd.registration_host.v1"
_CONFIG_NAME = "prepared-registration.json"
_RUNTIME_NAME = "prepared-runtime"
_CONTROL_NAME = "prepared-registration-control"
_COMMANDS = ((TASK_ARTIFACT_BINDING, "put"), (TASK_LEDGER_BINDING, "publish"))


@dataclass(frozen=True)
class RegistrationHost:
    """Exact persisted authority plus optional captured bytes for a new write."""

    publication: BindingPublicationPolicy
    bootstrap: PreparationBootstrapPolicy
    runtime_root: Path
    configuration: bytes

    def check_configuration(self) -> None:
        """Refuse replacement of the authority selected at discovery/provisioning."""
        if (self.runtime_root.parent / _CONFIG_NAME).read_bytes() != self.configuration:
            raise PermissionError("persisted registration configuration changed")

    def captured_runtime(self) -> CapturedFileImage:
        self.check_configuration()
        if self.runtime_root.is_symlink() or not self.runtime_root.is_dir():
            raise ValueError("prepared registration runtime directory is absent or invalid")
        image = capture_file_image(self.runtime_root)
        if image.manifest.ref != self.bootstrap.runtime_image:
            raise PermissionError("persisted registration runtime bytes changed")
        return image


def registration_publication(workspace: Path, *, existing: bool = False) -> BindingPublicationPolicy:
    """Fixed host profiles share one durable context, independent of the worker install."""
    control = workspace.resolve() / ".vcscore" / _CONTROL_NAME
    identity = control / "context.json"
    if identity.is_symlink() or (existing and not identity.is_file()):
        raise ValueError("registration inspection requires the original ownership context")
    return BindingPublicationPolicy(control, _COMMANDS, ((TASK_LEDGER_BINDING, "publish"),))


def load_registration_host(workspace: Path) -> RegistrationHost | None:
    """Load strict host configuration without reading the captured runtime bytes."""
    repo = workspace.resolve() / ".vcscore"
    path = repo / _CONFIG_NAME
    if not path.exists():
        return None
    try:
        configuration = path.read_bytes()
        value = json.loads(configuration)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("prepared registration host configuration is unreadable") from exc
    if type(value) is not dict or set(value) != {"schema", "runtime_image", "profile", "limits"}:
        raise ValueError("invalid prepared registration host configuration")
    if value["schema"] != _CONFIG_SCHEMA or type(value["runtime_image"]) is not dict:
        raise ValueError("unsupported prepared registration host configuration")
    limits = value["limits"]
    if type(limits) is not dict or set(limits) != set(asdict(PreparationLimits())):
        raise ValueError("invalid prepared registration limits")
    control = repo / _CONTROL_NAME
    bootstrap = PreparationBootstrapPolicy(
        control,
        FileImageRef(**value["runtime_image"]),
        TASK_ARTIFACT_BINDING,
        INTERPRETER,
        BOOTSTRAP,
        IMPORT_PATHS,
        limits=PreparationLimits(**limits),
        profile=value["profile"],
    )
    # Recovery uses retained images, not the local provisioning copy. Validate that copy only
    # when admitting new preparation; its loss must not prevent opening the recovery owner.
    runtime_root = repo / _RUNTIME_NAME
    return RegistrationHost(registration_publication(workspace), bootstrap, runtime_root, configuration)


def provision_registration_host(workspace: Path) -> tuple[RegistrationHost, CapturedFileImage]:
    """Capture the reviewed running installation once and atomically select it."""
    existing = load_registration_host(workspace)
    if existing is not None:
        return existing, existing.captured_runtime()
    repo = workspace.resolve() / ".vcscore"
    if not repo.is_dir():
        raise ValueError("prepared registration requires an initialized workspace")
    lock_path = repo / ".prepared-registration.lock"
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = load_registration_host(workspace)
        if existing is not None:
            return existing, existing.captured_runtime()
        selected = repo / _RUNTIME_NAME
        if selected.is_symlink() or (selected.exists() and not selected.is_dir()):
            raise ValueError("incomplete registration runtime selection is invalid")
        staging = Path(tempfile.mkdtemp(prefix=".prepared-runtime-", dir=repo))
        destination = staging / "image"
        try:
            image = assemble_preparation_runtime(destination)
            if selected.exists():
                # Lost selection response or interrupted configuration. Never
                # derive authority from the orphan's bytes or overwrite them.
                if capture_file_image(selected).manifest.ref != image.manifest.ref:
                    raise PermissionError("unconfigured registration runtime differs from the verified target")
            else:
                destination.replace(selected)
        finally:
            remove_host_tree(staging, ignore_errors=True)
        facts = runtime_platform()
        config = {
            "schema": _CONFIG_SCHEMA,
            "runtime_image": image.manifest.ref.to_json(),
            "profile": facts["system_profile"],
            "limits": asdict(PreparationLimits()),
        }
        config_path = repo / _CONFIG_NAME
        temporary = config_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(config, sort_keys=True, separators=(",", ":")))
        temporary.replace(config_path)
        host = load_registration_host(workspace)
        assert host is not None
        return host, image


def configure_registration_core(core: VcsCore, host: RegistrationHost) -> None:
    """Install the persisted authority in a core constructed before first capture."""
    core.configure_registration_preparation(host.publication, host.bootstrap)


__all__ = [
    "RegistrationHost",
    "configure_registration_core",
    "load_registration_host",
    "provision_registration_host",
    "registration_publication",
]
