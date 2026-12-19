"""Pure v4 declarations for prepared execution; registration adoption is coordinated separately.

No legacy epoch dispatch, Python introspection, artifact access or authority issuance lives here.
The admitted contract defines an obligation; this module cannot attest to a worker's honesty.
"""

from __future__ import annotations

import hashlib
import inspect
import keyword
from dataclasses import dataclass

from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, fields, read_json, record
from shepherd_dialect.workspace_control.prepared_types import matches_type, parameter_grant, validate_type
from shepherd_dialect.workspace_control.task_values import (
    TASK_VALUE_SCHEMA,
    TaskValue,
    decode_call,
    decode_value,
    encode_call,
)

PREPARED_CONTRACT_SCHEMA = "shepherd.task_contract.v4"
PREPARED_DECLARATION_SCHEMA = "shepherd.prepared_declaration.v1"
PREPARE_DECLARATION_SCHEMA = "shepherd.prepare_declaration.v1"
PREPARE_DERIVED_DECLARATION_SCHEMA = "shepherd.prepare_declaration.v2"
DERIVE_CEILING_INTENT = "derive"
_KINDS = {
    "positional_only": inspect.Parameter.POSITIONAL_ONLY,
    "positional_or_keyword": inspect.Parameter.POSITIONAL_OR_KEYWORD,
    "variadic_positional": inspect.Parameter.VAR_POSITIONAL,
    "keyword_only": inspect.Parameter.KEYWORD_ONLY,
    "variadic_keyword": inspect.Parameter.VAR_KEYWORD,
}


def _policy(value: object) -> dict[str, object]:
    canonical_bytes(value)
    policy = record(value)
    if policy and policy not in ({"may_default": "ReadOnly"}, {"may_default": "ReadWrite"}):
        raise ValueError("prepared profile permits only a named repository policy or no repository policy")
    return policy


def validate_contract(value: object) -> None:
    """Validate the supported v4 algebra, default values and independently derived grants."""
    canonical_bytes(value)
    contract = record(value)
    fields(contract, {"schema", "value_schema", "parameters", "return_type", "docstring", "intrinsic_policy"})
    if contract["schema"] != PREPARED_CONTRACT_SCHEMA or contract["value_schema"] != TASK_VALUE_SCHEMA:
        raise ValueError("unsupported prepared contract or value schema")
    if type(contract["docstring"]) is not str:
        raise ValueError("prepared docstring must be an exact string")
    policy = _policy(contract["intrinsic_policy"])
    validate_type(contract["return_type"])
    parameters = array(contract["parameters"])
    names: set[str] = set()
    variadics: set[str] = set()
    last_kind = -1
    positional_default = False
    for raw_parameter in parameters:
        parameter = record(raw_parameter)
        name, kind = parameter.get("name"), parameter.get("kind")
        if type(name) is not str or not name.isidentifier() or keyword.iskeyword(name) or name in names:
            raise ValueError("prepared parameter names must be unique Python identifiers")
        names.add(name)
        if type(kind) is not str or kind not in _KINDS:
            raise ValueError("unsupported prepared parameter kind")
        rank = _KINDS[kind]
        if rank < last_kind:
            raise ValueError("prepared parameters are out of order")
        last_kind = rank
        has_default = parameter.get("has_default")
        if type(has_default) is not bool:
            raise ValueError("prepared has_default must be an exact boolean")
        if kind in {"variadic_positional", "variadic_keyword"}:
            if kind in variadics or has_default:
                raise ValueError("repeated variadic parameter or variadic default")
            variadics.add(kind)
        if rank < inspect.Parameter.VAR_POSITIONAL:
            if positional_default and not has_default:
                raise ValueError("required positional parameter follows a default")
            positional_default = has_default
        annotation = parameter.get("annotation")
        grant = parameter_grant(annotation, name)
        expected = {"name", "kind", "annotation", "has_default"}
        if has_default:
            expected.add("default")
        if grant is not None:
            expected.add("grant")
            mutates = record(array(record(grant)["clauses"])[0])["mutates"]
            allowed_policies = {"ReadWrite"} if mutates else {"ReadOnly", "ReadWrite"}
            if has_default or kind in variadics or policy.get("may_default") not in allowed_policies:
                raise ValueError("handle parameter requires its matching policy and no variadic/default binding")
            if canonical_bytes(parameter.get("grant")) != canonical_bytes(grant):
                raise ValueError("prepared grant disagrees with the annotation-derived descriptor")
        fields(parameter, expected)
        if has_default and not matches_type(annotation, decode_value(parameter["default"])):
            raise ValueError("prepared default violates its annotation")


def derive_prepared_ceiling_from_parameters(parameters: object) -> tuple[dict[str, object], str]:
    """Independently derive the concrete first-profile ceiling and its provenance."""
    grants = []
    for raw_parameter in array(parameters):
        parameter = record(raw_parameter)
        name = parameter.get("name")
        if type(name) is not str:
            raise ValueError("prepared parameter requires a name before ceiling derivation")
        grant = parameter_grant(parameter.get("annotation"), name)
        if grant is not None:
            grants.append(grant)
    if not grants:
        return ({"may_default": "ReadWrite"}, "default")
    mutates = any(
        record(clause).get("mutates") is True for grant in grants for clause in array(record(grant)["clauses"])
    )
    return ({"may_default": "ReadWrite" if mutates else "ReadOnly"}, "derived")


def derive_prepared_ceiling(contract: PreparedTaskContract) -> tuple[dict[str, object], str]:
    """Derive a concrete ceiling from an already admitted contract."""
    return derive_prepared_ceiling_from_parameters(contract.to_json()["parameters"])


def _bind_python_call(
    signature: inspect.Signature, args: tuple[object, ...], kwargs: dict[str, object]
) -> inspect.BoundArguments:
    """Preserve Python call semantics, including positional-only names in **kwargs."""
    parameters = tuple(signature.parameters.values())
    variadic_keyword = next((p.name for p in parameters if p.kind == inspect.Parameter.VAR_KEYWORD), None)
    positional_only = {p.name for p in parameters if p.kind == inspect.Parameter.POSITIONAL_ONLY}
    # CPython 3.12's inspect binder rejects defaulted positional-only names in
    # kwargs, although actual calls collect them in **kwargs. Keep those names
    # out of named binding; required positional arguments must still be supplied.
    named_kwargs = kwargs if variadic_keyword is None else {k: v for k, v in kwargs.items() if k not in positional_only}
    bound = signature.bind(*args, **named_kwargs)
    bound.apply_defaults()
    if variadic_keyword is not None:
        consumed_names = {
            p.name
            for p in parameters
            if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        # Rebuild from the original keyword sequence so interleaved extras retain
        # their order. Positional-only and variadic parameter names are extras.
        bound.arguments[variadic_keyword] = {k: v for k, v in kwargs.items() if k not in consumed_names}
    return bound


@dataclass(frozen=True)
class PreparedTaskContract:
    """Deeply immutable v4 declaration, independent of live callables and artifact identity."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        value = read_json(self.canonical_bytes)
        validate_contract(value)
        if canonical_bytes(value) != self.canonical_bytes:
            raise ValueError("stored prepared contract must be canonical")

    @classmethod
    def from_json(cls, value: object) -> PreparedTaskContract:
        """Admit a new record through the same validator as persisted byte readback."""
        return cls(canonical_bytes(value))

    def to_json(self) -> dict[str, object]:
        return record(read_json(self.canonical_bytes))

    @property
    def digest(self) -> str:
        """Return contract identity without source location or worker provenance."""
        return "sha256:" + hashlib.sha256(self.canonical_bytes).hexdigest()

    def bind_values(self, /, *args: object, **kwargs: object) -> inspect.BoundArguments:
        """Bind ordinary values from the record, supplying fresh tagged defaults.

        Handle-bearing contracts require the separate custody-aware execution adapter. Value
        transport is a tree: aliases/cycles and mutation sharing with the caller are not promised.
        """
        return self.bind_call(args, kwargs, handle_slots={})

    def bind_call(
        self, args: tuple[object, ...], kwargs: dict[str, object], *, handle_slots: dict[str, object]
    ) -> inspect.BoundArguments:
        """Bind ordinary inputs and opaque, separately resolved handle slots.

        This pure operation checks layout, not authority. Positional inputs address only ordinary
        parameters; handle slots are supplied exclusively by the execution adapter. Slots never
        enter the value codec. The returned layout includes fresh recorded defaults.
        """
        args, kwargs = decode_call(encode_call(args, kwargs))
        parameters = [record(item) for item in array(self.to_json()["parameters"])]
        handle_names = {p["name"] for p in parameters if "grant" in p}
        if (
            type(handle_slots) is not dict
            or any(type(name) is not str for name in handle_slots)
            or set(handle_slots) != handle_names
            or handle_names & kwargs.keys()
        ):
            raise ValueError("handle parameters require independent custody resolution without input collisions")
        signature_parameters = []
        for parameter in parameters:
            name, kind = parameter["name"], parameter["kind"]
            assert isinstance(name, str)
            assert isinstance(kind, str)
            signature_parameters.append(
                inspect.Parameter(
                    name,
                    _KINDS[kind],
                    default=decode_value(parameter["default"]) if parameter["has_default"] else inspect.Parameter.empty,
                )
            )
        ordinary = inspect.Signature([p for p in signature_parameters if p.name not in handle_names])
        bound = _bind_python_call(ordinary, args, kwargs)
        for parameter in parameters:
            name = parameter["name"]
            assert isinstance(name, str)
            if name in handle_names:
                continue
            value = bound.arguments[name]
            items = (
                value
                if parameter["kind"] == "variadic_positional"
                else value.values()
                if parameter["kind"] == "variadic_keyword"
                else (value,)
            )
            if any(not matches_type(parameter["annotation"], item) for item in items):
                raise ValueError("argument violates the prepared contract")
        complete = inspect.Signature(signature_parameters).bind_partial()
        complete.arguments.update(
            {
                p.name: handle_slots[p.name] if p.name in handle_names else bound.arguments[p.name]
                for p in signature_parameters
            }
        )
        return complete

    def validate_result(self, value: TaskValue) -> object:
        """Check a decoded value against the recorded return type, without constructing user objects."""
        if type(value) is not TaskValue:
            raise ValueError("result requires a validated TaskValue")
        decoded = value.decode()
        if not matches_type(self.to_json()["return_type"], decoded):
            raise ValueError("result violates the prepared contract")
        return decoded


def admit_prepared_declaration(
    raw: bytes, *, intrinsic_policy: object, derive_policy: bool = False
) -> PreparedTaskContract:
    """Admit worker bytes under host policy, after the caller establishes clean preparation.

    This function establishes neither process outcome nor artifact/provenance truth. Its caller
    must supply the final host-selected policy and separately establish launch and cleanup facts.
    """
    expected_policy = _policy(intrinsic_policy)
    if derive_policy and expected_policy:
        raise ValueError("derived ceiling intent requires an empty input policy")
    envelope = record(read_json(raw))
    fields(envelope, {"schema", "contract"})
    if envelope["schema"] != PREPARED_DECLARATION_SCHEMA:
        raise ValueError("unsupported prepared declaration envelope")
    contract = PreparedTaskContract.from_json(envelope["contract"])
    if derive_policy:
        expected_policy, _provenance = derive_prepared_ceiling(contract)
    if canonical_bytes(contract.to_json()["intrinsic_policy"]) != canonical_bytes(expected_policy):
        raise ValueError("worker declaration changed the host-selected intrinsic policy")
    return contract
