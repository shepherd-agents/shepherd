"""Bounded, exact builtin JSON for the prepared record epoch."""

from __future__ import annotations

import json
import math
from typing import cast

from shepherd_dialect.workspace_control.task_wire import decode_task_json

MAX_BYTES = 65_536
MAX_DEPTH = 64
MAX_COLLECTION = 128
MAX_INTEGER_DIGITS = 4096
_INTEGER_LIMIT = 10**MAX_INTEGER_DIGITS


def record(value: object) -> dict[str, object]:
    """Require an exact builtin object with exact string keys."""
    if type(value) is not dict or any(type(key) is not str for key in value):
        raise ValueError("prepared record requires an exact string-keyed object")
    return cast("dict[str, object]", value)


def array(value: object) -> list[object]:
    """Require an exact builtin JSON array."""
    if type(value) is not list:
        raise ValueError("prepared record requires an exact array")
    return cast("list[object]", value)


def fields(value: dict[str, object], expected: set[str]) -> None:
    """Reject missing and surplus fields equally."""
    if set(value) != expected:
        raise ValueError("prepared record has missing or unsupported fields")


def scalar(value: object) -> None:
    """Validate without coercion, repr, or user serialization hooks."""
    if type(value) is str:
        if len(value) > MAX_BYTES or len(value.encode("utf-8", errors="strict")) > MAX_BYTES:
            raise ValueError("prepared string exceeds byte limit")
    elif type(value) is int:
        if not -_INTEGER_LIMIT < value < _INTEGER_LIMIT:
            raise ValueError("prepared integer exceeds digit limit")
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("prepared float must be finite")
    elif value is not None and type(value) is not bool:
        raise ValueError("unsupported prepared scalar")


def _validate(value: object, depth: int, budget: list[int]) -> None:
    budget[0] -= 1
    if budget[0] < 0 or depth > MAX_DEPTH:
        raise ValueError("prepared JSON exceeds structural limits")
    if type(value) in (dict, list):
        values = record(value) if type(value) is dict else array(value)
        if len(values) > MAX_COLLECTION:
            raise ValueError("prepared JSON exceeds collection limit")
        if type(values) is dict:
            for key, item in values.items():
                scalar(key)
                budget[0] -= len(key)
                _validate(item, depth + 1, budget)
        else:
            for item in values:
                _validate(item, depth + 1, budget)
    else:
        scalar(value)
        if type(value) is str:
            budget[0] -= len(value)


def canonical_bytes(value: object) -> bytes:
    """Encode bounded records, sorting object fields but never ordered entries."""
    _validate(value, 0, [MAX_BYTES])
    chunks = bytearray()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    for chunk in encoder.iterencode(value):
        encoded = chunk.encode("utf-8", errors="strict")
        if len(chunks) + len(encoded) > MAX_BYTES:
            raise ValueError("prepared JSON exceeds byte limit")
        chunks.extend(encoded)
    return bytes(chunks)


def read_json(raw: bytes) -> object:
    """Decode complete bytes and apply the same bounds as construction."""
    if type(raw) is not bytes:
        raise ValueError("prepared wire requires exact bytes")
    value = decode_task_json(raw, max_bytes=MAX_BYTES, max_depth=MAX_DEPTH, max_collection=MAX_COLLECTION)
    _validate(value, 0, [MAX_BYTES])
    return value
