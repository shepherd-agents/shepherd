"""Persisted host configuration for ordinary prepared task registration."""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from vcs_core.file_images import CapturedFileImage, FileImageRef, capture_file_image, remove_host_tree
from vcs_core.runtime_api import (
    BindingPublicationPolicy,
    PreparationBootstrapPolicy,
    PreparationLimits,
    RegistrationControl,
    VcsCore,
)

from shepherd_dialect.host_bootstrap import workspace_repository
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.preparation_runtime import (
    BOOTSTRAP,
    IMPORT_PATHS,
    INTERPRETER,
    assemble_preparation_runtime,
    runtime_platform,
)

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control.registration_records import RegistrationReceipt

_CONFIG_SCHEMA = "shepherd.registration_host.v1"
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
        if RegistrationControl(self.runtime_root.parent).read() != self.configuration:
            raise PermissionError("persisted registration configuration changed")

    def captured_runtime(self) -> CapturedFileImage:
        self.check_configuration()
        if self.runtime_root.is_symlink() or not self.runtime_root.is_dir():
            raise ValueError("prepared registration runtime directory is absent or invalid")
        image = capture_file_image(self.runtime_root)
        if image.manifest.ref != self.bootstrap.runtime_image:
            raise PermissionError("persisted registration runtime bytes changed")
        return image


def _observed_registrations(core: VcsCore) -> dict[str, RegistrationReceipt]:
    """Read the publication journals and independent dialect cleanup facts without preparing a worker."""
    from vcs_core.runtime_api import read_binding_publications

    from shepherd_dialect.workspace_control.preparation_attempts import read_preparation_attempt
    from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
    from shepherd_dialect.workspace_control.registration_records import (
        RECEIPT_SCHEMA,
        AdmittedRegistration,
        RegistrationReceipt,
    )

    control = Path(core.store.repo_path) / _CONTROL_NAME
    policy = BindingPublicationPolicy(control, _COMMANDS, ((TASK_LEDGER_BINDING, "publish"),))
    found = {}
    for observed, raw, staged in read_binding_publications(core, policy):
        registration = AdmittedRegistration(raw)
        request = registration.request.to_json()
        operation = request["operation_id"]
        reference = f"publication:v1:{request['context_id']}:{hashlib.sha256(operation.encode()).hexdigest()}"
        if observed.operation_ref != reference or observed.request_digest != registration.digest:
            raise ValueError("registration journal and admitted identity disagree")
        pending = False
        if not registration.request.is_agent:
            attempt = read_preparation_attempt(control / "dialect-attempts", operation)
            if attempt is not None:
                if attempt.mechanism_ref is not None and attempt.mechanism_ref.split(":")[2] != request["context_id"]:
                    raise ValueError("registration attempt context mismatch")
                pending |= (
                    not RegistrationPreparationOwner._process_clean(attempt)
                    or attempt.image_cleanup is None
                    or attempt.image_cleanup.state != "clean"
                )
            elif observed.outcome == "published":
                raise ValueError(f"missing preparation attempt evidence for {reference}")
            elif TASK_ARTIFACT_BINDING in staged:
                pending = True
        outcome = "recovery_required" if pending and observed.outcome == "pending" else observed.outcome
        found[reference] = RegistrationReceipt.from_json(
            {
                "schema": RECEIPT_SCHEMA,
                "operation_ref": reference,
                "request_digest": observed.request_digest,
                "journal_oid": observed.journal_oid,
                "state": observed.state,
                "outcome": outcome,
                "world_oid": observed.world_oid,
                "selected_heads": dict(observed.selected_heads),
                "cleanup_pending": observed.cleanup_pending or pending,
            }
        )
    return found


def registration_blockers(core: VcsCore) -> list[str]:
    """List registration obligations requiring their original owner."""
    return [
        ref
        for ref, receipt in _observed_registrations(core).items()
        if receipt.to_json()["cleanup_pending"] or receipt.to_json()["outcome"] == "pending"
    ]


def inspect_registration(core: VcsCore, operation_ref: str) -> RegistrationReceipt:
    """Resolve one exact operation from an existing inspection session."""
    receipt = _observed_registrations(core).get(operation_ref)
    if receipt is None:
        raise ValueError("unknown registration operation in this workspace")
    return receipt


def repair_registration(
    workspace_id: str, operation_ref: str, *, action: Literal["resume", "cancel"]
) -> RegistrationReceipt:
    """Finish one interrupted registration from its installation. Never prepare new Python source."""
    from vcs_core.runtime_api import detached_core, workspace_info

    from shepherd_dialect.workspace_control.drivers import (
        ShepherdTaskArtifactDriver,
        ShepherdTaskLedgerDriver,
        mint_ledger_write_authority,
    )
    from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
    from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace

    if action not in {"resume", "cancel"}:
        raise ValueError("expected an explicit registration action")
    core = detached_core(workspace_id, substrates=[ShepherdTaskLedgerDriver(), ShepherdTaskArtifactDriver()])
    with ShepherdWorkspace._maintenance(core, registration=True) as ws:
        if workspace_info(workspace_id)["state"] != "detached":
            raise ValueError("detached registration repair requires confirmed checkout loss")
        inspect_registration(core, operation_ref)
        repo = Path(core.store.repo_path)
        host = _load_host(repo, existing=True)
        policy = host.publication if host is not None else _publication_at(repo, existing=True)
        bootstrap = host.bootstrap if host is not None else None
        core.configure_registration_preparation(policy, bootstrap)
        owner = RegistrationPreparationOwner(
            ws.tasks,
            publication=policy,
            bootstrap=bootstrap,
            runtime=None,
            ledger_authority=mint_ledger_write_authority(),
        )
        if action == "cancel":
            return owner.cancel(operation_ref)
        receipt = owner.resume(operation_ref)
        if receipt.to_json()["outcome"] != "pending":
            return receipt
        if owner.publication.read_staged_binding(operation_ref, TASK_LEDGER_BINDING) is None:
            if not owner._admitted(operation_ref).request.is_agent:
                raise ValueError(
                    "Python preparation did not complete. Cancel this exact registration before restoring."
                )
            owner.prepare_candidate(operation_ref)
        return owner.publish_candidate(operation_ref)


def registration_publication(workspace: Path, *, existing: bool = False) -> BindingPublicationPolicy:
    """Fixed host profiles share one durable context, independent of the worker install."""
    return _publication_at(workspace_repository(workspace), existing=existing)


def _publication_at(repository: Path, *, existing: bool) -> BindingPublicationPolicy:
    control = repository / _CONTROL_NAME
    identity = control / "context.json"
    if identity.is_symlink() or (existing and not identity.is_file()):
        raise ValueError("registration inspection requires the original ownership context")
    return BindingPublicationPolicy(control, _COMMANDS, ((TASK_LEDGER_BINDING, "publish"),))


def load_registration_host(workspace: Path) -> RegistrationHost | None:
    """Load strict host configuration without reading the captured runtime bytes."""
    return _load_host(workspace_repository(workspace), existing=False)


def _load_host(repo: Path, *, existing: bool) -> RegistrationHost | None:
    try:
        configuration = RegistrationControl(repo).read()
        value = json.loads(configuration)
    except FileNotFoundError:
        return None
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
    return RegistrationHost(_publication_at(repo, existing=existing), bootstrap, runtime_root, configuration)


def provision_registration_host(workspace: Path) -> tuple[RegistrationHost, CapturedFileImage]:
    """Capture the reviewed running installation once and atomically select it."""
    existing = load_registration_host(workspace)
    if existing is not None:
        return existing, existing.captured_runtime()
    repo = workspace_repository(workspace)
    if not repo.is_dir():
        raise ValueError("prepared registration requires an initialized workspace")
    control = RegistrationControl(repo)
    with control.hold():
        # The repository was resolved before taking publication ownership.
        # Do not reacquire the lower-ranked installation lock here.
        existing = _load_host(repo, existing=False)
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
        control.publish(json.dumps(config, sort_keys=True, separators=(",", ":")).encode())
        host = _load_host(repo, existing=False)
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
    "registration_blockers",
    "registration_publication",
]
