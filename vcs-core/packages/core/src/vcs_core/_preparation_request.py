"""Validated requests for a fixed bounded preparation profile."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from vcs_core._preparation_image import PreparationImageLease
from vcs_core._preparation_records import (
    PREPARATION_PROFILE,
    PREPARATION_PROFILES,
    PreparationLimits,
    canonical,
    digest,
    owned_reference,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


def relative_path(value: str, *, root_allowed: bool = False) -> None:
    """Validate raw relative spelling before pathlib can discard components."""
    if type(value) is not str or not value or any(ord(c) < 32 for c in value):
        raise ValueError("invalid preparation relative path")
    if root_allowed and value == ".":
        return
    if PurePosixPath(value).is_absolute() or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ValueError("preparation launch paths must be normalized image-relative paths")


def validate_preparation_launch(interpreter: str, bootstrap: str, import_paths: tuple[str, ...], cwd: str) -> None:
    """Share the fixed launch shape between host policy and individual requests."""
    relative_path(interpreter)
    relative_path(bootstrap)
    relative_path(cwd, root_allowed=True)
    if type(import_paths) is not tuple or not 1 <= len(import_paths) <= 128:
        raise ValueError("preparation requires bounded explicit import paths")
    for path in import_paths:
        relative_path(path, root_allowed=True)


def validate_preparation_environment(environment: object) -> None:
    """Validate inert declared environment at admission and launch with one policy."""
    if type(environment) not in (dict, MappingProxyType):
        raise ValueError("preparation environment requires an exact bounded mapping")
    values = cast("Mapping[str, str]", environment)
    if len(values) > 128:
        raise ValueError("preparation environment requires an exact bounded mapping")
    for key, value in values.items():
        if type(key) is not str or type(value) is not str or not key or "=" in key or "\0" in key + value:
            raise ValueError("invalid preparation environment value")
        if key in {
            "PATH",
            "LANG",
            "HOME",
            "PWD",
            "TMPDIR",
            "TMP",
            "TEMP",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        } or key.startswith(("PYTHON", "DYLD_", "LD_", "LC_")):
            raise ValueError("reserved preparation environment key")
    if len(canonical(dict(values))) > 65_536:
        raise ValueError("preparation environment exceeds its byte bound")


@dataclass(frozen=True)
class PreparationRequest:
    """One immutable request; image identity replaces physical paths in its digest."""

    attempt_id: str
    image: PreparationImageLease
    interpreter: str
    bootstrap: str
    import_paths: tuple[str, ...]
    cwd: str
    environment: Mapping[str, str]
    stdin: bytes
    limits: PreparationLimits = field(default_factory=PreparationLimits)
    scratch: None = None
    profile: str = PREPARATION_PROFILE
    schema: str = "vcs_core.preparation_request.v2"

    def __post_init__(self) -> None:
        if type(self.attempt_id) is not str or not self.attempt_id or len(self.attempt_id.encode()) > 128:
            raise ValueError("invalid preparation attempt identity")
        if type(self.image) is not PreparationImageLease or type(self.limits) is not PreparationLimits:
            raise ValueError("preparation requires issued image custody and exact limits")
        if (
            self.schema != "vcs_core.preparation_request.v2"
            or self.profile not in PREPARATION_PROFILES
            or self.scratch is not None
            or self.profile != self.image.profile
        ):
            raise ValueError("unsupported preparation profile/request")
        validate_preparation_launch(self.interpreter, self.bootstrap, self.import_paths, self.cwd)
        validate_preparation_environment(self.environment)
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))
        if type(self.stdin) is not bytes or len(self.stdin) > 65_536:
            raise ValueError("preparation input exceeds its byte bound")

    @property
    def digest(self) -> str:
        return digest(
            {
                "schema": self.schema,
                "image": self.image.digest,
                "profile": self.profile,
                "interpreter": self.interpreter,
                "bootstrap": self.bootstrap,
                "import_paths": self.import_paths,
                "cwd": self.cwd,
                "environment": dict(self.environment),
                "stdin": base64.b64encode(self.stdin).decode("ascii"),
                "limits": asdict(self.limits),
                "scratch": None,
            }
        )

    @property
    def residue_ref(self) -> str:
        """Opaque correlation available before launch for owner-loss reconciliation."""
        return owned_reference("preparation", self.image._context_id, self.attempt_id, self.digest)
