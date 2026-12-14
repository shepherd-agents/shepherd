"""Immutable structural values for prepared execution; no arbitrary object codecs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import cast

from shepherd_dialect.workspace_control._prepared_json import (
    MAX_BYTES,
    MAX_COLLECTION,
    array,
    canonical_bytes,
    fields,
    read_json,
    record,
    scalar,
)

TASK_VALUE_SCHEMA = "shepherd.task_value.v1"
TASK_CALL_SCHEMA = "shepherd.task_call.v1"
MAX_VALUE_DEPTH = 16
_SCALARS = {"none": type(None), "bool": bool, "int": int, "float": float, "str": str}


def encode_value(value: object) -> dict[str, object]:
    """Encode a builtin value as a tagged node; reject object graphs outside the profile."""
    return _encode(value, 0, [MAX_BYTES])


def _encode(value: object, depth: int, budget: list[int]) -> dict[str, object]:
    budget[0] -= 1
    if depth > MAX_VALUE_DEPTH or budget[0] < 0:
        raise ValueError("task value exceeds structural limits")
    for tag, builtin in _SCALARS.items():
        if type(value) is builtin:
            scalar(value)
            if type(value) is str:
                budget[0] -= len(value)
            return {"type": tag, "value": value}
    if type(value) in (list, tuple):
        sequence = cast("list[object] | tuple[object, ...]", value)
        if len(sequence) > MAX_COLLECTION:
            raise ValueError("task value exceeds collection limit")
        return {
            "type": "list" if type(value) is list else "tuple",
            "items": [_encode(item, depth + 1, budget) for item in sequence],
        }
    if type(value) is dict:
        if len(value) > MAX_COLLECTION:
            raise ValueError("task value exceeds collection limit")
        entries: list[object] = []
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError("task dictionary keys must be exact strings")
            scalar(key)
            budget[0] -= len(key)
            entries.append([key, _encode(item, depth + 1, budget)])
        return {"type": "map", "items": entries}
    raise ValueError("unsupported task value; no object or handle reconstruction")


def decode_value(node: object) -> object:
    """Validate and reconstruct one independent value tree from a tagged node."""
    canonical_bytes(node)
    return _decode(node, 0)


def _decode(node: object, depth: int) -> object:
    if depth > MAX_VALUE_DEPTH:
        raise ValueError("task value exceeds nesting limit")
    value = record(node)
    tag = value.get("type")
    if type(tag) is not str:
        raise ValueError("task value tag must be a string")
    if tag in _SCALARS:
        fields(value, {"type", "value"})
        item = value["value"]
        if type(item) is not _SCALARS[tag]:
            raise ValueError("task scalar disagrees with its tag")
        scalar(item)
        return item
    if tag not in {"list", "tuple", "map"}:
        raise ValueError("unsupported task value tag")
    fields(value, {"type", "items"})
    items = array(value["items"])
    if tag == "map":
        result: dict[str, object] = {}
        for raw_pair in items:
            pair = array(raw_pair)
            if len(pair) != 2 or type(pair[0]) is not str or pair[0] in result:
                raise ValueError("task map requires unique ordered string entries")
            result[pair[0]] = _decode(pair[1], depth + 1)
        return result
    sequence = [_decode(item, depth + 1) for item in items]
    return tuple(sequence) if tag == "tuple" else sequence


@dataclass(frozen=True)
class TaskValue:
    """Canonical value identity; every decode returns a fresh mutable value tree."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        envelope = record(read_json(self.canonical_bytes))
        fields(envelope, {"schema", "value"})
        if envelope["schema"] != TASK_VALUE_SCHEMA:
            raise ValueError("unsupported task value schema")
        decode_value(envelope["value"])
        if canonical_bytes(envelope) != self.canonical_bytes:
            raise ValueError("stored task value must be canonical")

    @classmethod
    def from_value(cls, value: object) -> TaskValue:
        """Freeze a supported runtime value into its sole encoding."""
        return cls(canonical_bytes({"schema": TASK_VALUE_SCHEMA, "value": encode_value(value)}))

    @classmethod
    def from_json(cls, value: object) -> TaskValue:
        """Admit an exact versioned envelope, never an old untagged default."""
        return cls(canonical_bytes(value))

    def to_json(self) -> dict[str, object]:
        return record(read_json(self.canonical_bytes))

    def decode(self) -> object:
        return decode_value(self.to_json()["value"])

    @property
    def digest(self) -> str:
        """Return semantic value identity, including dictionary entry order."""
        return "sha256:" + hashlib.sha256(self.canonical_bytes).hexdigest()


def encode_call(args: tuple[object, ...], kwargs: dict[str, object]) -> bytes:
    """Encode ordered call values, with each argument starting at logical depth zero."""
    if type(args) is not tuple or type(kwargs) is not dict:
        raise ValueError("task call requires exact tuple/dict containers")
    if len(args) > MAX_COLLECTION or len(kwargs) > MAX_COLLECTION or any(type(key) is not str for key in kwargs):
        raise ValueError("task call exceeds bounds or has invalid keyword keys")
    return canonical_bytes(
        {
            "schema": TASK_CALL_SCHEMA,
            "value_schema": TASK_VALUE_SCHEMA,
            "args": [encode_value(value) for value in args],
            "kwargs": [[key, encode_value(value)] for key, value in kwargs.items()],
        }
    )


def decode_call(raw: bytes) -> tuple[tuple[object, ...], dict[str, object]]:
    """Decode an exact call envelope without erasing keyword order."""
    envelope = record(read_json(raw))
    fields(envelope, {"schema", "value_schema", "args", "kwargs"})
    if envelope["schema"] != TASK_CALL_SCHEMA or envelope["value_schema"] != TASK_VALUE_SCHEMA:
        raise ValueError("unsupported task call schema")
    args = tuple(decode_value(value) for value in array(envelope["args"]))
    kwargs: dict[str, object] = {}
    for raw_pair in array(envelope["kwargs"]):
        pair = array(raw_pair)
        if len(pair) != 2 or type(pair[0]) is not str or pair[0] in kwargs:
            raise ValueError("task call requires unique ordered keyword entries")
        kwargs[pair[0]] = decode_value(pair[1])
    return args, kwargs
