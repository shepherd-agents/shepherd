"""Regression cases shared by current compiler/readback and task-process admission."""

from dataclasses import replace

import pytest

from shepherd_dialect.workspace_control.task_contracts import (
    CanonicalTypeNode,
    CompiledTaskContract,
    TaskParameterContract,
    compile_task_contract_from_source,
)
from shepherd_dialect.workspace_control.task_wire import decode_task_json


@pytest.mark.parametrize("raw", [b'"\xff"', '"\\ud800"', '{"x":1,"x":2}', "[1e999]", '{"x":NaN}', "{}\n{}"])
def test_strict_task_wire_refuses_encoding_and_json_ambiguity(raw):
    with pytest.raises(ValueError):
        decode_task_json(raw)


def test_wire_preserves_valid_scalar_types_and_unicode():
    assert decode_task_json('{"text":"é","items":[false,0,0.0,null]}') == {"text": "é", "items": [False, 0, 0.0, None]}
    items = decode_task_json("[false,0,0.0]")
    assert [type(item) for item in items] == [bool, int, float]


def test_wire_limits_include_encoded_bytes_and_nested_collections():
    with pytest.raises(ValueError, match="byte limit"):
        decode_task_json('"é"', max_bytes=3)
    with pytest.raises(ValueError, match="nesting"):
        decode_task_json("[[[0]]]", max_depth=2)
    with pytest.raises(ValueError, match="array size"):
        decode_task_json('{"x":[1,2]}', max_collection=1)


@pytest.mark.parametrize(("symbol", "count"), [("builtins.int", 1), ("builtins.list", 2), ("builtins.dict", 1)])
def test_invalid_generic_refused_at_construction_and_readback(symbol, count):
    args = [CanonicalTypeNode(kind="name", symbol="builtins.str")] * count
    with pytest.raises(ValueError, match="base or argument count"):
        CanonicalTypeNode(kind="generic", symbol=symbol, args=args)
    with pytest.raises(ValueError, match="base or argument count"):
        CanonicalTypeNode.from_json(
            {
                "schema": "shepherd.type_node.v2",
                "kind": "generic",
                "symbol": symbol,
                "args": [arg.to_json() for arg in args],
            }
        )


@pytest.mark.parametrize(
    ("kinds", "defaults"),
    [
        (("variadic_positional", "variadic_positional"), (False, False)),
        (("variadic_keyword", "variadic_keyword"), (False, False)),
        (("keyword_only", "positional_only"), (False, False)),
        (("positional_only", "positional_or_keyword"), (True, False)),
    ],
)
def test_invalid_signature_refused_at_construction_and_readback(kinds, defaults):
    parameters = tuple(
        TaskParameterContract(name=name, kind=kind, annotation=None, has_default=default)
        for name, kind, default in zip(("a", "b"), kinds, defaults, strict=True)
    )
    with pytest.raises(ValueError):
        CompiledTaskContract(module="fixture", entrypoint="work", parameters=parameters, return_type=None, docstring="")
    raw = compile_task_contract_from_source(
        module_name="fixture", qualname="work", source_text="def work(): ..."
    ).to_json()
    raw["parameters"] = [parameter.to_json() for parameter in parameters]
    with pytest.raises(ValueError):
        CompiledTaskContract.from_json(raw)


def test_grant_boolean_is_not_an_integer_at_any_parameter_ingress():
    contract = compile_task_contract_from_source(
        module_name="fixture",
        qualname="work",
        source_text="from shepherd import GitRepo, May, ReadOnly\ndef work(repo: May[GitRepo, ReadOnly]): ...",
    )
    raw = contract.parameters[0].to_json()
    raw["grant"]["clauses"][0]["mutates"] = 0
    with pytest.raises(TypeError, match="mutates"):
        TaskParameterContract.from_json(raw)
    with pytest.raises(TypeError, match="mutates"):
        replace(contract.parameters[0], grant=raw["grant"])


def test_valid_all_kind_signature_and_constructor_sequences_are_stable():
    contract = compile_task_contract_from_source(
        module_name="fixture",
        qualname="work",
        source_text="def work(a, /, b=1, *items, required, option=2, **rest) -> dict[str, list[int]]: ...",
    )
    parameters = list(contract.parameters)
    copied = replace(contract, parameters=parameters)
    parameters.clear()
    assert copied.canonical_bytes == contract.canonical_bytes
    assert CompiledTaskContract.from_json(contract.to_json()).canonical_bytes == contract.canonical_bytes
