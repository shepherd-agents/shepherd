"""Bind an admitted publication's stored images to independently configured preparation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vcs_core._file_image import FileImageManifest, FileImageRef, combine_file_images
from vcs_core._image_request import PreparationImageRequest
from vcs_core._preparation import _ISSUER, PreparationCapability
from vcs_core._preparation_io import context_identity, existing_context_identity
from vcs_core._preparation_records import (
    PREPARATION_PROFILE,
    PREPARATION_PROFILES,
    PreparationLimits,
    PreparationPolicy,
    canonical,
)
from vcs_core._preparation_request import PreparationRequest, validate_preparation_launch

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from vcs_core._binding_publication import BindingPublicationPolicy
    from vcs_core.vcscore import VcsCore


@dataclass(frozen=True)
class RegistrationControl:
    """Bounded host operations on registration configuration inside a resolved store."""

    repository: Path

    def hold(self) -> AbstractContextManager[None]:
        """Serialize independent provisioners on the permanent publication lock."""
        from vcs_core._host_locks import publication_lock

        return publication_lock(self.repository / ".prepared-registration.lock", blocking=True)

    def read(self) -> bytes:
        """Read existing configuration without following links or provisioning state."""
        from vcs_core._posix_primitives import read_owned_file

        return read_owned_file(self.repository / "prepared-registration.json", maximum=1_048_576)

    def publish(self, configuration: bytes) -> None:
        """Sync a complete first configuration, then its containing directory."""
        from vcs_core._posix_primitives import publish_bytes

        publish_bytes(self.repository / "prepared-registration.json", configuration, exclusive=True)


@dataclass(frozen=True)
class PreparationBootstrapPolicy:
    """Host permission to elaborate new task images under one immutable runtime."""

    control_root: Path
    runtime_image: FileImageRef
    artifact_binding: str
    interpreter: str
    bootstrap: str
    import_paths: tuple[str, ...]
    cwd: str = "."
    limits: PreparationLimits = field(default_factory=PreparationLimits)
    profile: str = PREPARATION_PROFILE

    def __post_init__(self) -> None:
        if type(self.runtime_image) is not FileImageRef or type(self.limits) is not PreparationLimits:
            raise ValueError("bootstrap requires exact runtime identity and limits")
        if self.profile not in PREPARATION_PROFILES:
            raise ValueError("unsupported bootstrap profile")
        if type(self.artifact_binding) is not str or not 1 <= len(self.artifact_binding.encode()) <= 512:
            raise ValueError("bootstrap requires an exact artifact binding")
        validate_preparation_launch(self.interpreter, self.bootstrap, self.import_paths, self.cwd)
        root = Path(self.control_root).absolute()
        if any(ord(char) < 32 for char in str(root)):
            raise ValueError("bootstrap control path contains control characters")
        object.__setattr__(self, "control_root", root)

    def to_json(self) -> dict[str, Any]:
        """Freeze host authority with admission; physical roots are administrative."""
        return self._record(context_identity(self.control_root))

    def _record(self, identity: str) -> dict[str, Any]:
        return {
            "schema": "vcs_core.preparation_bootstrap.v1",
            "context_id": identity,
            "runtime_image": self.runtime_image.to_json(),
            "artifact_binding": self.artifact_binding,
            "profile": self.profile,
            "launch": {
                "interpreter": self.interpreter,
                "bootstrap": self.bootstrap,
                "import_paths": list(self.import_paths),
                "cwd": self.cwd,
            },
            "limits": asdict(self.limits),
        }


@dataclass(frozen=True)
class _PreparationBinding:
    reference: str
    policy: PreparationBootstrapPolicy

    def admit(self, owner: VcsCore) -> None:
        """Short control admission only; worker waits never hold the owner lock."""
        with owner._lock, owner._patch_manager.guard():
            if owner._publication_policy is None:
                raise PermissionError("preparation requires publication ownership")
            publication = owner.binding_publication_capability(owner._publication_policy)
            publication._admit(self.reference)
            history = publication._history(self.reference)
            if self.reference not in publication._live or history.tip.payload["status"] != "opened":
                raise PermissionError("preparation requires an explicitly resumed open publication")
            if history.tip.payload["causal_links"]["publication"]["preparation"] != self.policy.to_json():
                raise PermissionError("recorded bootstrap configuration changed")

    def validate_request(self, request: PreparationRequest) -> None:
        actual = (request.interpreter, request.bootstrap, request.import_paths, request.cwd)
        expected = (self.policy.interpreter, self.policy.bootstrap, self.policy.import_paths, self.policy.cwd)
        if actual != expected or request.profile != self.policy.profile:
            raise PermissionError("preparation changed its bound launch declaration")


def validate_preparation_images(
    policy: PreparationBootstrapPolicy, runtime: FileImageManifest, task: FileImageManifest
) -> FileImageManifest:
    """Validate the launch namespace before staging and again at stored-image binding.

    This checks pure manifest facts. It neither imports submitted code nor issues
    permission to prepare it; host configuration and live admission remain separate.
    """
    if type(policy) is not PreparationBootstrapPolicy or type(runtime) is not FileImageManifest:
        raise ValueError("preparation namespace requires exact policy and image records")
    if runtime.ref != policy.runtime_image:
        raise PermissionError("registration runtime differs from host configuration")
    combined = combine_file_images(runtime, task)
    runtime_paths = {entry["path"]: entry for entry in runtime.entries()}
    files: tuple[str, ...] = (policy.interpreter, policy.bootstrap)
    if policy.profile == "linux-glibc-cpython312-nochild.v1":
        from vcs_core._preparation_linux import CERTIFICATE, CERTIFICATE_DIRECTORY, LOADER

        files += (LOADER, CERTIFICATE)
        if runtime_paths.get(CERTIFICATE_DIRECTORY, {}).get("kind") != "directory":
            raise PermissionError("Linux certificate directory must belong to the pinned runtime")
    for path in files:
        if runtime_paths.get(path, {}).get("kind") != "file":
            raise PermissionError("interpreter and bootstrap must belong to the pinned runtime")
    paths = {entry["path"]: entry for entry in combined.entries()}
    for path in (*policy.import_paths, policy.cwd):
        if paths.get(path, {}).get("kind") != "directory":
            raise ValueError("bootstrap directory is absent from captured images")
    return combined


def bind_registration_preparation(
    owner: VcsCore, reference: str, request: PreparationImageRequest, policy: PreparationBootstrapPolicy
) -> PreparationCapability:
    """Read retained admission and issue one exact capability; this never launches a worker."""
    if type(policy) is not PreparationBootstrapPolicy or policy is not owner._preparation_bootstrap_policy:
        raise PermissionError("registration preparation is not host configured")
    if type(request) is not PreparationImageRequest or request.runtime_image.ref != policy.runtime_image:
        raise PermissionError("registration runtime differs from host configuration")
    if owner._publication_policy is None:
        raise PermissionError("bootstrap binding requires configured publication ownership")
    publication = owner.binding_publication_capability(owner._publication_policy)
    if publication.context_id != context_identity(policy.control_root):
        raise PermissionError("bootstrap and publication must use the same control context")
    history = publication._history(reference)
    if history.tip.payload["causal_links"]["publication"]["preparation"] != policy.to_json():
        raise PermissionError("recorded bootstrap configuration changed")
    manifests = publication.read_staged_images(
        reference, policy.artifact_binding, (request.runtime_image, request.task_image)
    )
    combined = validate_preparation_images(policy, *manifests)
    exact = PreparationPolicy(policy.control_root, (combined.ref.digest,), policy.limits, policy.profile)
    return PreparationCapability(
        owner, exact, request, issuer=_ISSUER, registration=_PreparationBinding(reference, policy)
    )


def validate_bootstrap_record(value: Any, control_root: Path) -> None:
    """Validate retained authority even when current host configuration has changed."""
    if value is None:
        return
    try:
        policy = PreparationBootstrapPolicy(
            control_root,
            FileImageRef(**value["runtime_image"]),
            value["artifact_binding"],
            value["launch"]["interpreter"],
            value["launch"]["bootstrap"],
            tuple(value["launch"]["import_paths"]),
            value["launch"]["cwd"],
            PreparationLimits(**value["limits"]),
            value["profile"],
        )
        if canonical(value) != canonical(policy._record(existing_context_identity(control_root))):
            raise ValueError("bootstrap record fields disagree with their exact schema")
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid recorded bootstrap policy") from exc


def configured_bootstrap(owner: VcsCore) -> dict[str, Any] | None:
    """Validate independent host configuration before opening an admitted journal."""
    policy = owner._preparation_bootstrap_policy
    if policy is None:
        return None
    publication = owner._publication_policy
    if type(policy) is not PreparationBootstrapPolicy or publication is None:
        raise PermissionError("bootstrap requires exact host and publication configuration")
    if policy.artifact_binding not in {binding for binding, _command in publication.commands}:
        raise PermissionError("bootstrap artifact binding is outside publication authority")
    value = policy.to_json()
    if value["context_id"] != context_identity(publication.control_root):
        raise PermissionError("bootstrap and publication must use the same control context")
    return value


def configure_registration_preparation(
    owner: VcsCore,
    publication: BindingPublicationPolicy,
    bootstrap: PreparationBootstrapPolicy | None,
) -> None:
    """Add bootstrap authority once, preserving an issued portable profile."""
    from vcs_core._binding_publication import BindingPublicationPolicy

    if type(publication) is not BindingPublicationPolicy:
        raise ValueError("registration configuration requires an exact publication policy")
    if bootstrap is None:
        if publication.without_preparation is None:
            raise PermissionError("bootstrap-free registration requires an explicit alternate profile")
        with owner._lock:
            if owner._publication_policy is not None and publication is not owner._publication_policy:
                raise PermissionError("binding publication is already configured")
            owner._publication_policy = publication
        return
    if type(bootstrap) is not PreparationBootstrapPolicy:
        raise ValueError("registration configuration requires exact policy values")
    if publication.control_root != bootstrap.control_root:
        raise ValueError("publication and preparation must share one control root")
    with owner._lock:
        if (
            publication is owner._publication_policy
            and publication.without_preparation is not None
            and owner._preparation_bootstrap_policy is None
        ):
            if bootstrap.artifact_binding in dict(
                publication.without_preparation
            ) or bootstrap.artifact_binding not in dict(publication.commands):
                raise PermissionError("bootstrap must target the primary profile only")
            owner._preparation_bootstrap_policy = bootstrap
            return
        if owner._publication_policy is not None or owner._preparation_bootstrap_policy is not None:
            if publication is owner._publication_policy and bootstrap is owner._preparation_bootstrap_policy:
                return
            raise PermissionError("registration preparation is already configured")
        if owner._publication_capability is not None:
            raise PermissionError("registration configuration cannot follow capability issuance")
        owner._publication_policy = publication
        owner._preparation_bootstrap_policy = bootstrap


def registration_bootstrap_record(owner: VcsCore, policy: PreparationBootstrapPolicy) -> dict[str, Any]:
    """Validate the caller's exact installed authority before exposing bootstrap facts."""
    if type(policy) is not PreparationBootstrapPolicy or policy is not owner._preparation_bootstrap_policy:
        raise PermissionError("registration preparation is not host configured")
    value = configured_bootstrap(owner)
    assert value is not None
    return value
