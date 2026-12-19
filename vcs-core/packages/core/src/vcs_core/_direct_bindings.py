"""Direct-construction binding names and lifecycle filtering for the coordinator."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

from vcs_core._substrate_driver import SubstrateDriver
from vcs_core.types import BoundSubstrate


def _default_binding_parts(substrate: object) -> tuple[str, str]:
    """Return ``(binding_name, substrate_type)`` for direct construction."""
    if isinstance(substrate, SubstrateDriver):
        binding = getattr(substrate, "binding", None)
        if isinstance(binding, str) and binding:
            driver_id = getattr(substrate, "driver_id", None)
            if isinstance(driver_id, str) and driver_id:
                return binding, driver_id
            raise TypeError(
                f"Substrate driver {type(substrate).__name__} declares no non-empty 'driver_id'; "
                "it cannot be bound through substrates=."
            )
        raise TypeError(
            f"Substrate driver {type(substrate).__name__} declares no non-empty 'binding'; "
            "it cannot be bound through substrates=."
        )
    name = getattr(substrate, "name", None)
    if isinstance(name, str) and name:
        return name, name
    binding = getattr(substrate, "binding", None)
    if isinstance(binding, str) and binding:
        return binding, binding
    raise TypeError(
        f"Substrate {type(substrate).__name__} declares neither a 'name' (lifecycle provider) "
        f"nor a 'binding' (SPI driver); it cannot be bound."
    )


def _default_bound_substrates(substrates: Sequence[object]) -> list[BoundSubstrate]:
    counts: dict[str, int] = {}
    for substrate in substrates:
        binding_label, _substrate_type = _default_binding_parts(substrate)
        counts[binding_label] = counts.get(binding_label, 0) + 1

    seen: dict[str, int] = {}
    bound: list[BoundSubstrate] = []
    for substrate in substrates:
        binding_label, substrate_type = _default_binding_parts(substrate)
        if counts[binding_label] == 1:
            binding_name = binding_label
        else:
            index = seen.get(binding_label, 0) + 1
            seen[binding_label] = index
            binding_name = f"{binding_label}-{index}"
        bound.append(
            BoundSubstrate(
                binding_name=binding_name,
                substrate_type=substrate_type,
                instance=substrate,
            )
        )
    return bound


def _is_lifecycle_substrate(instance: object) -> bool:
    name = getattr(instance, "name", None)
    if not isinstance(name, str) or not name:
        return False
    return any(
        hasattr(instance, attr)
        for attr in (
            "activate",
            "deactivate",
            "python_patches",
            "system_hooks",
            "materializers",
            "branch",
            "prepare_merge",
            "discard",
        )
    )


def _lifecycle_bindings(bindings: Sequence[BoundSubstrate]) -> list[BoundSubstrate]:
    return [binding for binding in bindings if _is_lifecycle_substrate(binding.instance)]
