"""Contract admission uses normative records, not purportedly trustworthy introspection."""

import copy
import inspect
import json
import subprocess
import sys

import pytest

from shepherd_dialect.workspace_control._prepared_json import MAX_BYTES, canonical_bytes
from shepherd_dialect.workspace_control.prepared_contracts import (
    PreparedTaskContract,
    admit_prepared_declaration,
)
from shepherd_dialect.workspace_control.prepared_types import PreparedType, matches_type, normalize_type
from shepherd_dialect.workspace_control.task_sources import _workspace_gitrepo_grants_by_param_contract
from shepherd_dialect.workspace_control.task_values import TaskValue, encode_value


def name(symbol):
    return {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": symbol}


def generic(symbol, *args):
    return {"schema": "shepherd.type_node.v3", "kind": "generic", "symbol": symbol, "args": list(args)}


def union(*args):
    return {"schema": "shepherd.type_node.v3", "kind": "union", "args": list(args)}


def parameter(name_, annotation, kind="positional_or_keyword"):
    return {"name": name_, "annotation": annotation, "kind": kind, "has_default": False}


def contract(parameters=None, return_type=None):
    return {
        "schema": "shepherd.task_contract.v4",
        "value_schema": "shepherd.task_value.v1",
        "parameters": parameters or [],
        "return_type": return_type or name("builtins.int"),
        "docstring": "Work.",
        "intrinsic_policy": {},
    }


def repository_contract():
    annotation = {
        "schema": "shepherd.type_node.v3",
        "kind": "annotated",
        "args": [name("shepherd.GitRepo")],
        "metadata": [{"kind": "gitrepo_grant", "profile": "readonly"}],
    }
    p = parameter("repo", annotation)
    p["grant"] = {
        "schema": "shepherd.workspace-control.gitrepo-grant.v1",
        "grant_ref": "signature:repo",
        "clauses": [{"binding_ref": "workspace", "mutates": False}],
    }
    result = contract([p], name("builtins.str"))
    result["intrinsic_policy"] = {"may_default": "ReadOnly"}
    return result


def declaration(value):
    return json.dumps({"schema": "shepherd.prepared_declaration.v1", "contract": value}).encode()


def reject_every_ingress(value):
    with pytest.raises(ValueError):
        PreparedTaskContract.from_json(value)
    with pytest.raises(ValueError):
        PreparedTaskContract(canonical_bytes(value))
    with pytest.raises(ValueError):
        admit_prepared_declaration(declaration(value), intrinsic_policy=value["intrinsic_policy"])


def test_literal_contract_and_type_goldens():
    golden = (
        b'{"docstring":"Work.","intrinsic_policy":{},"parameters":[],"return_type":'
        b'{"kind":"name","schema":"shepherd.type_node.v3","symbol":"builtins.int"},'
        b'"schema":"shepherd.task_contract.v4","value_schema":"shepherd.task_value.v1"}'
    )
    assert PreparedTaskContract.from_json(contract()).canonical_bytes == golden
    assert PreparedTaskContract(golden).to_json() == contract()
    assert PreparedType.from_json(name("builtins.int")).canonical_bytes == (
        b'{"kind":"name","schema":"shepherd.type_node.v3","symbol":"builtins.int"}'
    )
    assert admit_prepared_declaration(declaration(contract()), intrinsic_policy={}).canonical_bytes == golden
    with pytest.raises(ValueError, match="canonical"):
        PreparedTaskContract(b" " + golden)


def test_ordered_tuple_defaults_are_immutable_and_survive_a_fresh_process():
    value = ({"z": [1], "a": [2]},)
    p = parameter("options", name("builtins.tuple"))
    p.update(has_default=True, default=encode_value(value))
    source = contract([p], name("builtins.str"))
    frozen = PreparedTaskContract.from_json(source)
    p["default"] = encode_value(({"wrong": 0},))
    before = frozen.digest
    first = frozen.bind_values().arguments["options"]
    first[0]["z"].append(7)
    assert frozen.bind_values().arguments["options"] == value
    assert frozen.digest == before
    reversed_source = frozen.to_json()
    reversed_source["parameters"][0]["default"] = encode_value(({"a": [2], "z": [1]},))
    assert PreparedTaskContract.from_json(reversed_source).digest != before
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract; "
            "c=PreparedTaskContract(sys.stdin.buffer.read()); "
            "work=lambda options=({'wrong': 0},): ''.join(options[0]); "
            "b=c.bind_values(); print(work(*b.args, **b.kwargs))",
        ],
        input=frozen.canonical_bytes,
        capture_output=True,
        timeout=20,
        check=True,
    )
    assert child.stdout == b"za\n"


def test_binding_all_five_kinds_and_result_validation():
    p = [
        parameter("a", name("builtins.int"), "positional_only"),
        parameter("b", name("builtins.str")),
        parameter("rest", name("builtins.int"), "variadic_positional"),
        parameter("flag", name("builtins.bool"), "keyword_only"),
        parameter("extras", name("builtins.int"), "variadic_keyword"),
    ]
    p[3].update(has_default=True, default=encode_value(False))
    frozen = PreparedTaskContract.from_json(contract(p, name("builtins.str")))
    bound = frozen.bind_values(1, "body", 3, z=4, a=5)
    assert bound.args == (1, "body", 3)
    assert list(bound.kwargs) == ["flag", "z", "a"]
    assert bound.kwargs == {"flag": False, "z": 4, "a": 5}
    with pytest.raises(TypeError):
        frozen.bind_values(a=1, b="body")
    with pytest.raises(ValueError):
        frozen.bind_values(True, "body")
    with pytest.raises(ValueError):
        frozen.bind_values(1, "body", 3, z=True)
    assert frozen.validate_result(TaskValue.from_value("result")) == "result"
    with pytest.raises(ValueError):
        frozen.validate_result(TaskValue.from_value(1))


@pytest.mark.parametrize(
    "signature",
    [
        "x=0, /, **extra",
        "self=0, /, **extra",
        "self, **extra",
        "x, y=1, /, z=2, *rest, flag=3, **extra",
        "x=0, /, y=2, *, flag=3",
        "x, /, y=2, *, flag",
        "x, y=2, *rest, flag=3, **extra",
        "*rest, flag=3, **extra",
        "*, flag, **extra",
        "**extra",
        "",
    ],
)
def test_recorded_binding_agrees_with_python_calls(signature):
    # These fixed, trusted fixtures use Python calls as the oracle. Introspection
    # supplies declaration fields only; inspect.Signature.bind is never the oracle.
    namespace = {}
    exec(f"def work({signature}):\n    return locals()\n", namespace)
    work = namespace["work"]
    parameters = []
    kinds = ("positional_only", "positional_or_keyword", "variadic_positional", "keyword_only", "variadic_keyword")
    for p in inspect.signature(work).parameters.values():
        entry = parameter(p.name, name("builtins.int"), kinds[p.kind])
        if p.default is not inspect.Parameter.empty:
            entry.update(has_default=True, default=encode_value(p.default))
        parameters.append(entry)
    frozen = PreparedTaskContract.from_json(contract(parameters, name("builtins.dict")))
    # Same-name positional-only keywords, required/defaulted parameters, duplicate
    # assignments, variadic names, unknown keys and keyword ordering interact here.
    keyword_orders = (
        (),
        ("x",),
        ("y",),
        ("z",),
        ("flag",),
        ("x", "flag"),
        ("flag", "x"),
        ("unknown", "x", "extra"),
        ("extra", "x", "unknown"),
        ("x", "y", "z", "flag"),
        ("z", "flag"),
        ("rest", "extra"),
        ("not an identifier",),
        ("self",),
    )
    for count in range(5):
        args = tuple(range(10, 10 + count))
        for keys in keyword_orders:
            kwargs = {key: 20 + index for index, key in enumerate(keys)}
            try:
                expected = work(*args, **kwargs)
            except TypeError:
                with pytest.raises(TypeError):
                    frozen.bind_values(*args, **kwargs)
            else:
                bound = frozen.bind_values(*args, **kwargs)
                assert bound.arguments == expected
                # Canonical value bytes also expose a changed **extra insertion order.
                actual = work(*bound.args, **bound.kwargs)
                assert TaskValue.from_value(actual) == TaskValue.from_value(expected)


def test_positional_only_keyword_uses_variadic_annotation_and_recorded_default():
    def work(x: int = 0, /, **extra: str) -> tuple:
        return x, extra

    x = parameter("x", name("builtins.int"), "positional_only")
    x.update(has_default=True, default=encode_value(0))
    frozen = PreparedTaskContract.from_json(
        contract([x, parameter("extra", name("builtins.str"), "variadic_keyword")], name("builtins.tuple"))
    )
    bound = PreparedTaskContract(frozen.canonical_bytes).bind_values(z="first", x="second", a="last")
    assert work(*bound.args, **bound.kwargs) == work(z="first", x="second", a="last")
    assert list(bound.arguments["extra"]) == ["z", "x", "a"]
    with pytest.raises(ValueError, match="argument violates"):
        frozen.bind_values(x=1)


def test_canonical_union_and_literal_producers_and_readers():
    integer, boolean = name("builtins.int"), name("builtins.bool")
    normalized = normalize_type(union(integer, union(boolean, integer)))
    assert normalized == union(boolean, integer)
    assert normalize_type(union(integer, integer)) == integer
    literal = {
        "schema": "shepherd.type_node.v3",
        "kind": "literal",
        "values": [encode_value(value) for value in (0, False, 0.0, False)],
    }
    normalized_literal = normalize_type(literal)
    assert len(normalized_literal["values"]) == 3
    assert matches_type(normalized_literal, False)
    assert matches_type(normalized_literal, 0)
    assert not matches_type({**literal, "values": [encode_value(0)]}, False)
    assert not matches_type({**literal, "values": [encode_value(0.0)]}, 0)
    for bad in (
        union(integer, boolean),
        union(integer, integer),
        union(integer),
        union(),
        literal,
        union(integer, union(integer, boolean)),
        union(integer, union()),
    ):
        reject_every_ingress(contract(return_type=bad))
    with pytest.raises(ValueError, match="empty union"):
        normalize_type(union(integer, union()))


@pytest.mark.parametrize(
    "annotation",
    [
        generic("builtins.int", name("builtins.str")),
        generic("builtins.list"),
        generic("builtins.dict", name("builtins.int"), name("builtins.int")),
        generic("builtins.tuple", name("typing.Ellipsis")),
        generic("builtins.list", name("typing.Ellipsis")),
        name("typing.Any"),
        name("builtins.set"),
        name("shepherd.GitRepo"),
        {"schema": "shepherd.type_node.v3", "kind": "nominal", "symbol": "fixture:User"},
        {"schema": "shepherd.type_node.v2", "kind": "name", "symbol": "builtins.int"},
        {**name("builtins.int"), "args": []},
        None,
    ],
)
def test_unsupported_and_malformed_types_refuse(annotation):
    value = contract()
    value["return_type"] = annotation
    reject_every_ingress(value)


def test_supported_container_types_and_type_depth():
    cases = [
        (generic("builtins.tuple"), (), (1,)),
        (generic("builtins.tuple", name("builtins.int"), name("typing.Ellipsis")), (1, 2), (True,)),
        (generic("builtins.dict", name("builtins.str"), name("builtins.int")), {"x": 1}, {"x": False}),
    ]
    for annotation, good, bad in cases:
        assert matches_type(annotation, good)
        assert not matches_type(annotation, bad)
    deep = name("builtins.int")
    for _ in range(16):
        deep = generic("builtins.list", deep)
    PreparedType.from_json(deep)
    with pytest.raises(ValueError, match="nesting"):
        PreparedType.from_json(generic("builtins.list", deep))


@pytest.mark.parametrize(
    "change",
    [
        {"name": "class"},
        {"name": ""},
        {"kind": "invented"},
        {"has_default": 0},
        {"has_default": True},
        {"default": encode_value(1)},
        {"has_default": True, "default": encode_value(False)},
        {"grant": None},
        {"extra": 1},
    ],
)
def test_parameter_exact_fields_and_defaults(change):
    p = parameter("x", name("builtins.int"))
    p.update(change)
    reject_every_ingress(contract([p]))


def test_parameter_shape_refusals():
    ordinary = parameter("x", name("builtins.int"))
    default = {**ordinary, "has_default": True, "default": encode_value(1)}
    variadic = parameter("args", name("builtins.int"), "variadic_positional")
    kw_variadic = parameter("kwargs", name("builtins.int"), "variadic_keyword")
    for parameters in (
        [ordinary, ordinary],
        [default, {**ordinary, "name": "y"}],
        [variadic, {**variadic, "name": "args2"}],
        [kw_variadic, {**kw_variadic, "name": "more"}],
        [variadic, ordinary],
        [{**variadic, "has_default": True, "default": encode_value(1)}],
    ):
        reject_every_ingress(contract(parameters))


def test_grants_are_derived_exactly_and_never_supply_custody():
    valid = repository_contract()
    frozen = admit_prepared_declaration(declaration(valid), intrinsic_policy={"may_default": "ReadOnly"})
    assert frozen.validate_result(TaskValue.from_value("read ok")) == "read ok"
    with pytest.raises(ValueError, match="custody"):
        frozen.bind_values(repo="/tmp/fake")
    for field, value in (("mutates", 0), ("mutates", True), ("binding_ref", "other"), ("path_prefix", "x")):
        bad = copy.deepcopy(valid)
        bad["parameters"][0]["grant"]["clauses"][0][field] = value
        reject_every_ingress(bad)
    bad = copy.deepcopy(valid)
    del bad["parameters"][0]["grant"]
    reject_every_ingress(bad)
    bad = copy.deepcopy(valid)
    bad["parameters"][0].update(has_default=True, default=encode_value(None))
    reject_every_ingress(bad)
    with pytest.raises(ValueError, match="host-selected"):
        admit_prepared_declaration(declaration(valid), intrinsic_policy={})


def test_host_independently_admits_the_exact_derived_ceiling():
    readonly = repository_contract()
    admitted = admit_prepared_declaration(declaration(readonly), intrinsic_policy={}, derive_policy=True)
    assert admitted.to_json()["intrinsic_policy"] == {"may_default": "ReadOnly"}

    widened = copy.deepcopy(readonly)
    widened["intrinsic_policy"] = {"may_default": "ReadWrite"}
    with pytest.raises(ValueError, match="host-selected"):
        admit_prepared_declaration(declaration(widened), intrinsic_policy={}, derive_policy=True)

    no_grants = contract()
    no_grants["intrinsic_policy"] = {"may_default": "ReadWrite"}
    admitted = admit_prepared_declaration(declaration(no_grants), intrinsic_policy={}, derive_policy=True)
    assert admitted.to_json()["intrinsic_policy"] == {"may_default": "ReadWrite"}

    no_grants["intrinsic_policy"] = {"may_default": "ReadOnly"}
    with pytest.raises(ValueError, match="host-selected"):
        admit_prepared_declaration(declaration(no_grants), intrinsic_policy={}, derive_policy=True)


def test_readwrite_handle_derives_mutating_grant_and_matching_policy():
    namespace = {}
    exec(
        "from shepherd import GitRepo, May, ReadWrite\ndef work(repo: May[GitRepo, ReadWrite]) -> int: return 1",
        namespace,
    )
    from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration

    contract = normalize_declaration(namespace["work"], intrinsic_policy={"may_default": "ReadWrite"})
    parameter = contract.to_json()["parameters"][0]
    assert parameter["grant"]["clauses"] == [{"binding_ref": "workspace", "mutates": True}]
    settlement_grant = _workspace_gitrepo_grants_by_param_contract(contract)["repo"]
    assert settlement_grant.clauses[0].mutates is None
    # The selected preparation profile refuses a writable signature under a read-only task ceiling.
    with pytest.raises(ValueError, match="matching policy"):
        normalize_declaration(namespace["work"], intrinsic_policy={"may_default": "ReadOnly"})
    with pytest.raises(ValueError, match="policy"):
        PreparedTaskContract.from_json({**contract.to_json(), "intrinsic_policy": {"may_default": "ReadOnly"}})


def test_readonly_prepared_handle_remains_nonmutating_in_settlement_grant():
    contract = PreparedTaskContract.from_json(repository_contract())

    settlement_grant = _workspace_gitrepo_grants_by_param_contract(contract)["repo"]

    assert settlement_grant.clauses[0].mutates is False


def test_metadata_position_and_policy_refusals():
    repo = repository_contract()
    annotation = repo["parameters"][0]["annotation"]
    for bad_type in (
        generic("builtins.list", annotation),
        union(name("builtins.int"), annotation),
        {**annotation, "args": [name("builtins.int")]},
        {**annotation, "metadata": annotation["metadata"] * 2},
        {**annotation, "metadata": [{"kind": "unknown"}]},
        {**annotation, "args": [annotation]},
    ):
        bad = copy.deepcopy(repo)
        bad["parameters"][0]["annotation"] = bad_type
        reject_every_ingress(bad)
    reject_every_ingress(contract(return_type=annotation))
    widened = copy.deepcopy(repo)
    widened["intrinsic_policy"] = {"may_default": "ReadWrite"}
    PreparedTaskContract.from_json(widened)
    for policy in ({"may_default": False}, {"allow": "all"}, {}):
        bad = copy.deepcopy(repo)
        bad["intrinsic_policy"] = policy
        reject_every_ingress(bad)


def test_contract_and_declaration_have_independent_complete_byte_bounds():
    value = contract()
    value["docstring"] = "x" * (MAX_BYTES - len(PreparedTaskContract.from_json(value).canonical_bytes) + len("Work."))
    frozen = PreparedTaskContract.from_json(value)
    assert len(frozen.canonical_bytes) == MAX_BYTES
    with pytest.raises(ValueError, match="byte limit"):
        admit_prepared_declaration(declaration(value), intrinsic_policy={})
    value["docstring"] += "x"
    with pytest.raises(ValueError, match="byte limit"):
        PreparedTaskContract.from_json(value)
    assert admit_prepared_declaration(declaration(contract()), intrinsic_policy={}).to_json() == contract()


@pytest.mark.parametrize("wrap", [lambda x: {"z": x}, lambda x: [x], lambda x: (x,)])
def test_maximum_default_depth_crosses_contract_and_preparation_bytes(wrap):
    value = 1
    for _ in range(16):
        value = wrap(value)
    p = parameter("options", name("builtins." + type(value).__name__))
    p.update(has_default=True, default=encode_value(value))
    admitted = admit_prepared_declaration(declaration(contract([p])), intrinsic_policy={})
    assert PreparedTaskContract(admitted.canonical_bytes).bind_values().arguments["options"] == value


def test_new_record_epoch_does_not_enable_dual_registry_readers():
    from shepherd_dialect.workspace_control.task_contracts import (
        CompiledTaskContract,
        compile_task_contract_from_source,
    )

    legacy = compile_task_contract_from_source(
        module_name="fixture", qualname="work", source_text="def work(x: int = 1) -> int: return x"
    )
    with pytest.raises(ValueError):
        PreparedTaskContract.from_json(legacy.to_json())
    with pytest.raises(ValueError):
        CompiledTaskContract.from_json(contract())


def test_wrong_record_epochs_missing_fields_and_worker_envelopes():
    for field, replacement in (
        ("schema", "shepherd.task_contract.v3"),
        ("value_schema", "unknown"),
        ("docstring", None),
    ):
        value = contract()
        value[field] = replacement
        reject_every_ingress(value)
    value = contract()
    value["module"] = "worker_assertion"
    reject_every_ingress(value)
    value = contract()
    del value["return_type"]
    reject_every_ingress(value)
    envelope = {"schema": "shepherd.prepared_declaration.v1", "contract": contract(), "host_fact": "honest"}
    with pytest.raises(ValueError):
        admit_prepared_declaration(json.dumps(envelope).encode(), intrinsic_policy={})


@pytest.mark.parametrize("kind", ["positional_only", "positional_or_keyword", "keyword_only"])
def test_record_binder_composes_opaque_handle_slots_with_ordinary_values(kind):
    source = repository_contract()
    source["parameters"][0]["kind"] = kind
    frozen = PreparedTaskContract.from_json(source)
    slot = object()
    bound = frozen.bind_call((), {}, handle_slots={"repo": slot})
    if kind == "keyword_only":
        assert bound.args == ()
        assert bound.kwargs == {"repo": slot}
    else:
        assert bound.args == (slot,)
        assert bound.kwargs == {}
    for supplied in ({}, {"other": slot}):
        with pytest.raises(ValueError, match="custody"):
            frozen.bind_call((), {}, handle_slots=supplied)
    with pytest.raises(ValueError, match="collisions"):
        frozen.bind_call((), {"repo": None}, handle_slots={"repo": slot})
