"""Fixed preparation bootstrap. Run only inside the bounded preparation image.

Loaded Python objects and this inspector are untrusted declaration producers.
The host independently validates the returned bytes and observes process facts.
"""

from __future__ import annotations

import importlib
import inspect
import sys
import types
import typing
from typing import Any

from shepherd import GitRepo

from shepherd_dialect.workspace_control._declaration_types import declaration_parameter
from shepherd_dialect.workspace_control._grant_values import TaskRepo, grant_profile
from shepherd_dialect.workspace_control._prepared_json import canonical_bytes, fields, read_json, record
from shepherd_dialect.workspace_control.prepared_contracts import (
    DERIVE_CEILING_INTENT,
    PREPARE_DECLARATION_SCHEMA,
    PREPARE_DERIVED_DECLARATION_SCHEMA,
    PreparedTaskContract,
    derive_prepared_ceiling_from_parameters,
)
from shepherd_dialect.workspace_control.prepared_types import PREPARED_TYPE_SCHEMA, normalize_type
from shepherd_dialect.workspace_control.task_values import encode_value

_KINDS = {
    inspect.Parameter.POSITIONAL_ONLY: "positional_only",
    inspect.Parameter.POSITIONAL_OR_KEYWORD: "positional_or_keyword",
    inspect.Parameter.VAR_POSITIONAL: "variadic_positional",
    inspect.Parameter.KEYWORD_ONLY: "keyword_only",
    inspect.Parameter.VAR_KEYWORD: "variadic_keyword",
}
_BASES = tuple(
    (value, "builtins." + value.__name__) for value in (bool, int, float, str, list, dict, tuple, type(None))
)
# CPython 3.11 only imports this module in client-side compiler tests.
# The pinned worker always uses the native 3.12 type alias implementation.
if sys.version_info >= (3, 12):
    from typing import TypeAliasType
else:
    from typing_extensions import TypeAliasType

_BARE_CONTAINERS = (typing.List, typing.Dict, typing.Tuple)  # noqa: UP006 — runtime object identities, not annotations


class UnsupportedDeclarationError(ValueError):
    """An authoring form has no meaning in the first prepared profile."""


def _node(value: Any, bindings: tuple[tuple[Any, Any], ...] = (), depth: int = 0) -> dict[str, Any]:
    if depth > 16:
        raise UnsupportedDeclarationError("recursive or excessively nested declaration type")
    for variable, replacement in bindings:
        if value is variable:
            remaining = tuple(pair for pair in bindings if pair[0] is not variable)
            return _node(replacement, remaining, depth + 1)
    if value is None:
        value = type(None)
    for base, symbol in (
        *_BASES,
        (GitRepo, "shepherd.GitRepo"),
        (TaskRepo, "shepherd.GitRepo"),
        (Ellipsis, "typing.Ellipsis"),
    ):
        if value is base:
            return {"schema": PREPARED_TYPE_SCHEMA, "kind": "name", "symbol": symbol}
    origin, args = typing.get_origin(value), typing.get_args(value)
    alias = value if type(value) is TypeAliasType else origin
    if type(alias) is TypeAliasType:
        parameters = alias.__type_params__
        if origin is not None and len(args) != len(parameters):
            raise UnsupportedDeclarationError("parameterized alias has invalid arity")
        nested = bindings + tuple(zip(parameters, args, strict=True)) if origin is not None else bindings
        return _node(alias.__value__, nested, depth + 1)
    result: dict[str, Any] = {"schema": PREPARED_TYPE_SCHEMA}
    if origin is typing.Annotated:
        if len(args) != 2:
            raise UnsupportedDeclarationError("only repository grant metadata is supported")
        return {
            **result,
            "kind": "annotated",
            "args": [_node(args[0], bindings, depth + 1)],
            "metadata": [{"kind": "gitrepo_grant", "profile": grant_profile(args[1])}],
        }
    if origin is typing.Union or origin is types.UnionType:
        return {**result, "kind": "union", "args": [_node(arg, bindings, depth + 1) for arg in args]}
    if origin is typing.Literal:
        return {**result, "kind": "literal", "values": [encode_value(arg) for arg in args]}
    for base, symbol in _BASES:
        if origin is base and base in (list, tuple, dict):
            # typing.Tuple is bare; tuple[()] has an empty fixed arity.
            if not args and any(value is bare for bare in _BARE_CONTAINERS):
                return {**result, "kind": "name", "symbol": symbol}
            return {
                **result,
                "kind": "generic",
                "symbol": symbol,
                "args": [_node(arg, bindings, depth + 1) for arg in args],
            }
    raise UnsupportedDeclarationError("unsupported runtime declaration type")


def normalize_declaration(fn: Any, *, intrinsic_policy: object, derive_policy: bool = False) -> PreparedTaskContract:
    """Elaborate the supported objects; never serialize user objects or infer trust."""
    selected_policy = record(intrinsic_policy)
    if derive_policy and selected_policy:
        raise UnsupportedDeclarationError("derived ceiling intent requires an empty input policy")
    if type(fn) is not types.FunctionType:
        raise UnsupportedDeclarationError("declaration requires a synchronous module function")
    if "__wrapped__" in fn.__dict__ or "__signature__" in fn.__dict__:
        raise UnsupportedDeclarationError("wrapper/signature overrides require a qualified execution adapter")
    if fn.__closure__ is not None or "<locals>" in fn.__qualname__ or fn.__name__ == "<lambda>":
        raise UnsupportedDeclarationError("closures, nested functions and lambdas are unsupported declarations")
    if fn.__code__.co_flags & (inspect.CO_COROUTINE | inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR):
        raise UnsupportedDeclarationError("async and generator declarations are unsupported")
    hints = typing.get_type_hints(fn, include_extras=True)
    parameters = []
    for parameter in inspect.signature(fn).parameters.values():
        if parameter.name not in hints:
            raise UnsupportedDeclarationError("every prepared parameter requires an annotation")
        bare_repo = (
            "readwrite"
            if derive_policy
            else {"ReadOnly": "readonly", "ReadWrite": "readwrite"}.get(str(selected_policy.get("may_default")))
        )
        parameters.append(
            declaration_parameter(
                parameter.name,
                _node(hints[parameter.name]),
                kind=_KINDS[parameter.kind],
                has_default=parameter.default is not inspect.Parameter.empty,
                default=parameter.default,
                bare_repo=bare_repo,
            )
        )
    if "return" not in hints:
        raise UnsupportedDeclarationError("prepared declaration requires a result annotation")
    if derive_policy:
        selected_policy, _provenance = derive_prepared_ceiling_from_parameters(parameters)
    return PreparedTaskContract.from_json(
        {
            "schema": "shepherd.task_contract.v4",
            "value_schema": "shepherd.task_value.v1",
            "parameters": parameters,
            "return_type": normalize_type(_node(hints["return"])),
            "docstring": (inspect.getdoc(fn) or "").replace("\r\n", "\n").replace("\r", "\n"),
            "intrinsic_policy": selected_policy,
        }
    )


def main() -> None:
    """Import and elaborate one declaration inside the already confined process."""
    request = record(read_json(sys.stdin.buffer.read(65_537)))
    schema = request.get("schema")
    derive_policy = schema == PREPARE_DERIVED_DECLARATION_SCHEMA
    fields(
        request,
        {"schema", "entrypoint", "contract_schema", "value_schema", "intrinsic_policy"}
        | ({"ceiling_intent"} if derive_policy else set()),
    )
    if (
        schema not in {PREPARE_DECLARATION_SCHEMA, PREPARE_DERIVED_DECLARATION_SCHEMA}
        or request["contract_schema"] != "shepherd.task_contract.v4"
        or request["value_schema"] != "shepherd.task_value.v1"
        or (derive_policy and request["ceiling_intent"] != DERIVE_CEILING_INTENT)
    ):
        raise ValueError("unsupported preparation envelope")
    entry = record(request["entrypoint"])
    fields(entry, {"module", "qualname"})
    if any(type(v) is not str or not all(p.isidentifier() for p in v.split(".")) for v in entry.values()):
        raise ValueError("invalid declaration entrypoint")
    fn = importlib.import_module(str(entry["module"]))
    for name in str(entry["qualname"]).split("."):
        fn = getattr(fn, name)
    contract = normalize_declaration(
        fn,
        intrinsic_policy=request["intrinsic_policy"],
        derive_policy=derive_policy,
    )
    sys.stdout.buffer.write(
        canonical_bytes({"schema": "shepherd.prepared_declaration.v1", "contract": contract.to_json()})
    )


if __name__ == "__main__":
    main()
