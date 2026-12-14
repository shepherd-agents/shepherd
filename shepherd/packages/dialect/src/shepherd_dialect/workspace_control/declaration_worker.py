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

import typing_extensions
from shepherd import GitRepo, ReadOnly, ReadWrite

from shepherd_dialect.workspace_control._prepared_json import canonical_bytes, fields, read_json, record
from shepherd_dialect.workspace_control.prepared_contracts import (
    DERIVE_CEILING_INTENT,
    PREPARE_DECLARATION_SCHEMA,
    PREPARE_DERIVED_DECLARATION_SCHEMA,
    PreparedTaskContract,
    derive_prepared_ceiling_from_parameters,
)
from shepherd_dialect.workspace_control.prepared_types import PREPARED_TYPE_SCHEMA, normalize_type, parameter_grant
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
_ALIASES = (getattr(typing, "TypeAliasType", None), typing_extensions.TypeAliasType)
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
    for base, symbol in (*_BASES, (GitRepo, "shepherd.GitRepo"), (Ellipsis, "typing.Ellipsis")):
        if value is base:
            return {"schema": PREPARED_TYPE_SCHEMA, "kind": "name", "symbol": symbol}
    origin, args = typing.get_origin(value), typing.get_args(value)
    alias = value if type(value) in _ALIASES else origin
    if type(alias) in _ALIASES:
        parameters = alias.__type_params__
        if origin is not None and len(args) != len(parameters):
            raise UnsupportedDeclarationError("parameterized alias has invalid arity")
        nested = bindings + tuple(zip(parameters, args, strict=True)) if origin is not None else bindings
        return _node(alias.__value__, nested, depth + 1)
    result: dict[str, Any] = {"schema": PREPARED_TYPE_SCHEMA}
    if origin is typing.Annotated:
        if len(args) != 2 or args[1] not in (ReadOnly, ReadWrite):
            raise UnsupportedDeclarationError("only repository grant metadata is supported")
        return {
            **result,
            "kind": "annotated",
            "args": [_node(args[0], bindings, depth + 1)],
            "metadata": [{"kind": "gitrepo_grant", "profile": "readonly" if args[1] is ReadOnly else "readwrite"}],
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
        annotation = _node(hints[parameter.name])
        if annotation == {"schema": PREPARED_TYPE_SCHEMA, "kind": "name", "symbol": "shepherd.GitRepo"}:
            if derive_policy:
                profile = "readwrite"
            elif selected_policy not in ({"may_default": "ReadOnly"}, {"may_default": "ReadWrite"}):
                raise UnsupportedDeclarationError("GitRepo requires an admitted repository ceiling")
            else:
                profile = "readonly" if selected_policy["may_default"] == "ReadOnly" else "readwrite"
            annotation = {
                "schema": PREPARED_TYPE_SCHEMA,
                "kind": "annotated",
                "args": [annotation],
                "metadata": [{"kind": "gitrepo_grant", "profile": profile}],
            }
        annotation = normalize_type(annotation, allow_handle=True)
        has_default = parameter.default is not inspect.Parameter.empty
        item: dict[str, Any] = {
            "name": parameter.name,
            "kind": _KINDS[parameter.kind],
            "annotation": annotation,
            "has_default": has_default,
        }
        if has_default:
            item["default"] = encode_value(parameter.default)
        grant = parameter_grant(annotation, parameter.name)
        if grant is not None:
            item["grant"] = grant
        parameters.append(item)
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
