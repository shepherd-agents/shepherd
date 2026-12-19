"""Canonical JSON identity helpers shared by the typed task record families.

This module owns the identity boundary the typed-compiler plan's Milestone H pins:
identity-bearing values are recursively validated and deeply frozen at construction,
``to_json()`` payloads are detached plain data, canonical bytes refuse non-standard
JSON (non-finite numbers, non-string keys, unsupported types), and digest citations
are validated as ``sha256:<64-hex>`` strings rather than interchangeable non-empty
strings. Substrate-engine free by construction, like the compiler it serves.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control.task_contracts import JsonValue

_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_IDENTITY_DEPTH = 32


def freeze_json_value(value: object, label: str, *, depth: int = 0) -> JsonValue:
    """Validate and deeply freeze one identity-bearing JSON value.

    Mappings become detached ``MappingProxyType`` copies and sequences become
    tuples, so no caller-owned mutable payload can move a digest after
    construction. Unsupported types, non-string keys, and non-finite numbers
    refuse — spelling them into an identity record is an error, not data.
    """
    if depth > _MAX_IDENTITY_DEPTH:
        raise ValueError(f"{label} exceeds the maximum identity nesting depth")
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} must contain only finite numbers")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{label} mapping keys must be strings")
            frozen[key] = freeze_json_value(item, label, depth=depth + 1)
        return MappingProxyType(frozen)  # type: ignore[return-value]
    if isinstance(value, list | tuple):
        # Each recursive result is a validated frozen JSON value; the tuple is its immutable array form.
        return cast("JsonValue", tuple(freeze_json_value(item, label, depth=depth + 1) for item in value))
    raise TypeError(f"{label} contains unsupported identity value type {type(value).__name__}")


def thaw_json_value(value: object) -> JsonValue:
    """Return a detached plain-JSON copy (dicts and lists) of a frozen value."""
    if isinstance(value, Mapping):
        return {str(key): thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [thaw_json_value(item) for item in value]
    return value  # type: ignore[return-value]


def canonical_json_bytes(value: Mapping[str, object], label: str = "canonical record") -> bytes:
    """Return the one canonical JSON encoding used by task identity records.

    The payload is validated (and detached) through the freeze/thaw pair first,
    so non-finite numbers, non-string keys, and non-JSON types refuse instead of
    silently entering identity bytes.
    """
    plain = thaw_json_value(freeze_json_value(value, label))
    if not isinstance(plain, dict):
        raise TypeError(f"{label} must be a JSON object")
    return json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def canonical_json_digest(value: Mapping[str, object], label: str = "canonical record") -> str:
    """Return a prefixed SHA-256 digest over canonical record bytes."""
    return f"sha256:{hashlib.sha256(canonical_json_bytes(value, label)).hexdigest()}"


def require_digest_citation(value: object, label: str) -> str:
    """Require one strictly-formed ``sha256:<64-hex>`` digest citation."""
    if not isinstance(value, str) or not _DIGEST_PATTERN.fullmatch(value):
        raise ValueError(f"{label} must be a sha256:<64-hex> digest citation")
    return value


__all__ = [
    "canonical_json_bytes",
    "canonical_json_digest",
    "freeze_json_value",
    "require_digest_citation",
    "thaw_json_value",
]
