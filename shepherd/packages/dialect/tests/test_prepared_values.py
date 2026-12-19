"""Prepared values preserve observable structure without object reconstruction."""

import json
import subprocess
import sys
from dataclasses import FrozenInstanceError

import pytest

from shepherd_dialect.workspace_control._prepared_json import MAX_BYTES, MAX_INTEGER_DIGITS, read_json
from shepherd_dialect.workspace_control.task_values import (
    TaskValue,
    decode_call,
    decode_value,
    encode_call,
    encode_value,
)


def test_ordered_value_golden_and_fresh_decode():
    golden = (
        b'{"schema":"shepherd.task_value.v1","value":{"items":'
        b'[["z",{"type":"int","value":1}],["a",{"type":"int","value":2}]],"type":"map"}}'
    )
    value = {"z": 1, "a": 2}
    frozen = TaskValue.from_value(value)
    assert frozen.canonical_bytes == golden
    assert list(TaskValue(golden).decode()) == ["z", "a"]
    value["changed"] = 3
    frozen.decode()["changed"] = 4
    assert list(frozen.decode()) == ["z", "a"]
    assert TaskValue.from_value({"a": 2, "z": 1}).digest != frozen.digest
    with pytest.raises(FrozenInstanceError):
        frozen.canonical_bytes = b"{}"


@pytest.mark.parametrize(("left", "right"), [([1], (1,)), (False, 0), (1, 1.0), (0.0, -0.0)])
def test_observable_value_distinctions_have_distinct_identity(left, right):
    assert TaskValue.from_value(left).digest != TaskValue.from_value(right).digest
    assert type(TaskValue.from_value(left).decode()) is type(left)


def test_ordinary_objects_and_subclasses_do_not_run_callbacks():
    class Hostile:
        def __repr__(self):
            pytest.fail("repr called")

        def __iter__(self):
            pytest.fail("iteration called")

    class HostileDict(dict):
        def items(self):
            pytest.fail("subclass items called")

    for value in (Hostile(), HostileDict(), b"bytes", {1: "key"}, {1, 2}, float("inf"), "\ud800"):
        with pytest.raises(ValueError):
            TaskValue.from_value(value)
    with pytest.raises(ValueError):
        TaskValue.from_json(HostileDict())


@pytest.mark.parametrize(
    "node",
    [
        {"type": "int", "value": False},
        {"type": "bool", "value": 0},
        {"type": "str", "value": "ok", "extra": 1},
        {"type": "GitRepo", "value": "/tmp"},
        {"type": "nominal", "module": "side_effects"},
        {"type": "map", "items": [["x", {"type": "int", "value": 1}], ["x", {"type": "int", "value": 2}]]},
        {"type": "map", "items": [[0, {"type": "int", "value": 1}]]},
        {"type": "list", "items": [None]},
    ],
)
def test_malformed_values_refuse_at_construction_and_readback(node):
    envelope = {"schema": "shepherd.task_value.v1", "value": node}
    with pytest.raises(ValueError):
        TaskValue.from_json(envelope)
    with pytest.raises(ValueError):
        TaskValue(json.dumps(envelope).encode())


@pytest.mark.parametrize(
    "raw",
    [
        b'{"x":0,"x":1}',
        b'{"x":1e999}',
        b'{"x":NaN}',
        b'{"x":"\xff"}',
        b'{"x":"\\ud800"}',
        b"{}{}",
        b"[]" + b" " * MAX_BYTES,
    ],
)
def test_strict_wire_refuses_before_admission(raw):
    with pytest.raises(ValueError):
        read_json(raw)


@pytest.mark.parametrize("wrap", [lambda x: {"z": x}, lambda x: [x], lambda x: (x,)])
def test_maximum_depth_crosses_real_request_and_result_bytes(wrap):
    value = 1
    for _ in range(16):
        value = wrap(value)
    assert TaskValue.from_value(value).decode() == value
    assert decode_call(encode_call((value,), {"z": value})) == ((value,), {"z": value})
    with pytest.raises(ValueError):
        TaskValue.from_value(wrap(value))
    with pytest.raises(ValueError):
        decode_value({"type": "list", "items": [encode_value(value)]})


def test_exact_byte_width_and_integer_bounds():
    for value in (list(range(128)), tuple(range(128)), {str(i): i for i in range(128)}):
        assert TaskValue.from_value(value).decode() == value
    assert len(decode_call(encode_call(tuple(range(128)), {}))[0]) == 128
    kwargs = {str(i): i for i in range(128)}
    assert list(decode_call(encode_call((), kwargs))[1]) == list(kwargs)
    for args, kwargs in ((tuple(range(129)), {}), ((), {str(i): i for i in range(129)})):
        with pytest.raises(ValueError):
            encode_call(args, kwargs)
    with pytest.raises(ValueError):
        TaskValue.from_value(list(range(129)))
    size = MAX_BYTES - len(TaskValue.from_value("").canonical_bytes)
    assert len(TaskValue.from_value("x" * size).canonical_bytes) == MAX_BYTES
    with pytest.raises(ValueError):
        TaskValue.from_value("x" * (size + 1))
    call_size = MAX_BYTES - len(encode_call(("",), {}))
    largest_call = encode_call(("x" * call_size,), {})
    assert len(largest_call) == MAX_BYTES
    assert decode_call(largest_call)[0] == ("x" * call_size,)
    with pytest.raises(ValueError):
        encode_call(("x" * (call_size + 1),), {})
    assert TaskValue.from_value(10**MAX_INTEGER_DIGITS - 1).decode() == 10**MAX_INTEGER_DIGITS - 1
    with pytest.raises(ValueError, match="digit limit"):
        TaskValue.from_value(10**MAX_INTEGER_DIGITS)
    raw = b"0"
    for _ in range(64):
        raw = b"[" + raw + b"]"
    read_json(raw)
    with pytest.raises(ValueError):
        read_json(b"[" + raw + b"]")


def test_cycles_refuse_and_aliases_become_independent_value_trees():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError):
        TaskValue.from_value(cycle)
    shared = [1]
    first, second = TaskValue.from_value((shared, shared)).decode()
    first.append(2)
    assert second == [1]


def test_fresh_interpreter_reads_only_versioned_value_bytes():
    frozen = TaskValue.from_value(({"z": [1], "a": [2]}, True))
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from shepherd_dialect.workspace_control.task_values import TaskValue; "
            "v=TaskValue(sys.stdin.buffer.read()).decode(); "
            "assert type(v) is tuple and type(v[1]) is bool; print(''.join(v[0]))",
        ],
        input=frozen.canonical_bytes,
        capture_output=True,
        timeout=20,
        check=True,
    )
    assert child.stdout == b"za\n"


def test_call_decoder_refuses_duplicate_kwargs_and_value_epoch():
    raw = json.loads(encode_call((), {"x": 1}))
    raw["kwargs"].append(raw["kwargs"][0])
    with pytest.raises(ValueError, match="unique"):
        decode_call(json.dumps(raw).encode())
    raw["kwargs"] = []
    raw["value_schema"] = "shepherd.task_value.v0"
    with pytest.raises(ValueError, match="schema"):
        decode_call(json.dumps(raw).encode())
