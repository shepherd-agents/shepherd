"""Installation identity, locator validation and configuration persistence for world stores.

Opening/creating the stores remains the manager's responsibility. This module owns
only the installation record; it does not change admission or publication ordering.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._publication_ownership import validate_publication_ownership
from vcs_core._world_types import SubstrateStoreIdentity, compact_json_bytes

if TYPE_CHECKING:
    from collections.abc import Mapping

INSTALLATION_SCHEMA = "vcscore/world-storage-installation/v3"
DEFAULT_COORDINATOR_LOCATOR = "worlds.git"


@dataclass(frozen=True)
class SubstrateStoreSpec:
    """Installation-local locator plus stable substrate store identity."""

    identity: SubstrateStoreIdentity
    locator: str

    def __post_init__(self) -> None:
        _validate_relative_locator(self.locator)

    def to_json(self) -> dict[str, object]:
        return {
            "identity": self.identity.to_json(),
            "locator": self.locator,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> SubstrateStoreSpec:
        raw_identity = value.get("identity")
        if not isinstance(raw_identity, dict):
            raise TypeError("substrate store spec identity must be an object")
        locator = value.get("locator")
        if not isinstance(locator, str) or not locator:
            raise ValueError("substrate store spec locator is required")
        return cls(identity=SubstrateStoreIdentity.from_json(raw_identity), locator=locator)


def _specs_by_id(stores: tuple[SubstrateStoreSpec, ...]) -> dict[str, SubstrateStoreSpec]:
    specs: dict[str, SubstrateStoreSpec] = {}
    for spec in stores:
        store_id = spec.identity.store_id
        if store_id in specs:
            raise ValueError(f"duplicate substrate store spec for {store_id!r}")
        specs[store_id] = spec
    return specs


def _installation_config_path(root: Path) -> Path:
    return root / "world-stores.json"


def _write_installation_config(
    root: Path,
    *,
    world_store_id: str,
    specs_by_id: Mapping[str, SubstrateStoreSpec],
) -> None:
    _installation_config_path(root).write_bytes(
        compact_json_bytes(_installation_config(world_store_id=world_store_id, specs_by_id=specs_by_id)) + b"\n",
    )


def _read_installation_config(root: Path) -> dict[str, object]:
    config_path = _installation_config_path(root)
    if not config_path.exists():
        raise InvalidRepositoryStateError(f"world storage installation config is missing: {config_path}")
    current = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(current, dict):
        raise InvalidRepositoryStateError("world-stores.json must contain a JSON object")
    return current


def _validate_installation_config(
    root: Path,
    *,
    world_store_id: str,
    specs_by_id: Mapping[str, SubstrateStoreSpec],
) -> None:
    current = _read_installation_config(root)
    if current.get("schema") != INSTALLATION_SCHEMA:
        raise InvalidRepositoryStateError(
            f"unsupported world storage installation schema: {current.get('schema')!r}. "
            "Preserve this store and initialize a fresh directory with only your project files."
        )
    if current.get("world_store_id") != world_store_id:
        raise InvalidRepositoryStateError("world storage installation world_store_id mismatch")
    validate_publication_ownership(root)
    current_specs = _store_specs_from_config(current)
    if set(current_specs) != set(specs_by_id):
        raise InvalidRepositoryStateError("world storage installation store set mismatch")
    for store_id, spec in specs_by_id.items():
        current_spec = current_specs[store_id]
        if current_spec.identity != spec.identity:
            raise InvalidRepositoryStateError(f"world storage installation identity mismatch for {store_id!r}")
        if current_spec.locator != spec.locator:
            raise InvalidRepositoryStateError(f"world storage installation locator mismatch for {store_id!r}")
    expected = _installation_config(world_store_id=world_store_id, specs_by_id=specs_by_id)
    if current != expected:
        raise InvalidRepositoryStateError("world storage installation config mismatch")


def _installation_config(
    *,
    world_store_id: str,
    specs_by_id: Mapping[str, SubstrateStoreSpec],
) -> dict[str, object]:
    return {
        "schema": INSTALLATION_SCHEMA,
        "world_store_id": world_store_id,
        "coordinator": DEFAULT_COORDINATOR_LOCATOR,
        "stores": {store_id: spec.to_json() for store_id, spec in sorted(specs_by_id.items())},
    }


def _store_specs_from_config(current: Mapping[str, object]) -> dict[str, SubstrateStoreSpec]:
    raw_stores = current.get("stores")
    if not isinstance(raw_stores, dict):
        raise InvalidRepositoryStateError("world storage installation stores must be an object")
    specs: dict[str, SubstrateStoreSpec] = {}
    for store_id, raw_spec in raw_stores.items():
        if not isinstance(store_id, str) or not isinstance(raw_spec, dict):
            raise InvalidRepositoryStateError("world storage installation stores must map strings to objects")
        specs[store_id] = SubstrateStoreSpec.from_json(raw_spec)
    return specs


def _validate_relative_locator(locator: str) -> None:
    path = Path(locator)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"substrate store locator must be a relative path without traversal: {locator!r}")
