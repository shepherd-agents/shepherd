"""Strict data-only validation of declaration locks and requests."""

from __future__ import annotations

from shepherd_dialect.workspace_control._declaration_types import named_type
from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, record
from shepherd_dialect.workspace_control.prepared_contracts import (
    PreparedTaskContract,
    derive_prepared_ceiling_from_parameters,
)

AGENT_SCHEMA = "shepherd.agent.v1"
AGENT_VALUE_TYPES = {t.__name__: t for t in (str, int, bool, float, list, tuple, dict)}
_RESERVED = frozenset({"args", "bindings", "may", "placement", "runtime"})


def validate_agent_contract(name: str, contract: PreparedTaskContract) -> None:
    """Validate the provider-only subset of the common task contract."""
    if (
        type(name) is not str
        or not 1 <= len(name.encode()) <= 512
        or any(c.isspace() or ord(c) < 32 or c == "@" for c in name)
    ):
        raise ValueError("agent name requires a bounded unversioned task id")
    if type(contract) is not PreparedTaskContract:
        raise ValueError("agent declaration requires an exact contract")
    data = contract.to_json()
    if (
        data["return_type"] != named_type("builtins.NoneType")
        or not str(data["docstring"]).strip()
        or "\r" in str(data["docstring"])
    ):
        raise ValueError("an agent requires nonempty instructions and a None result")
    parameters = array(data["parameters"])
    if data["intrinsic_policy"] != derive_prepared_ceiling_from_parameters(parameters)[0]:
        raise ValueError("agent ceiling disagrees with its grants")
    for raw in parameters:
        item = record(raw)
        param = str(item["name"])
        if param in _RESERVED or (param == "repo" and "grant" not in item):
            raise ValueError(f"{param!r} is a reserved run option")
        if item["kind"] != "positional_or_keyword":
            raise ValueError("agent parameters must be ordinary named parameters")
        if "grant" not in item and item["annotation"] not in [
            named_type("builtins." + key) for key in AGENT_VALUE_TYPES
        ]:
            raise ValueError("unsupported agent value type")
    canonical_bytes({"schema": AGENT_SCHEMA, "name": name, "contract": data})
