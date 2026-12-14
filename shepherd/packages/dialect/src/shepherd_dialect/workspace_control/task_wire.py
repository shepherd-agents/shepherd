"""Strict plain-JSON decoding at the task-process boundary.

This checks encoding and JSON structure, not a task's value schema or the truth of
worker assertions. Collection bounds apply to decoded data; launchers must bound
collection of process output independently.
"""

from __future__ import annotations

import json
import math


def decode_task_json(
    raw: str | bytes,
    *,
    max_bytes: int | None = None,
    max_depth: int = 32,
    max_collection: int | None = None,
) -> object:
    """Decode one UTF-8 JSON document without coercion, duplicate keys or nonfinite numbers."""
    if type(raw) is bytes:
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError("task JSON exceeds byte limit")
        text = raw.decode("utf-8", errors="strict")
    elif type(raw) is str:
        encoded = raw.encode("utf-8", errors="strict")
        if max_bytes is not None and len(encoded) > max_bytes:
            raise ValueError("task JSON exceeds byte limit")
        text = raw
    else:
        raise TypeError("task JSON must be UTF-8 bytes or text")

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate task JSON key")
            result[key] = value
        return result

    def finite_float(value: str) -> float:
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("task JSON numbers must be finite")
        return result

    def bad_constant(value: str) -> object:
        raise ValueError(f"unsupported task JSON constant: {value}")

    def validate(value: object, depth: int = 0) -> None:
        if depth > max_depth:
            raise ValueError("task JSON exceeds nesting limit")
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
        elif isinstance(value, dict):
            if max_collection is not None and len(value) > max_collection:
                raise ValueError("task JSON exceeds object size limit")
            for key, item in value.items():
                key.encode("utf-8", errors="strict")
                validate(item, depth + 1)
        elif isinstance(value, list):
            if max_collection is not None and len(value) > max_collection:
                raise ValueError("task JSON exceeds array size limit")
            for item in value:
                validate(item, depth + 1)

    try:
        result = json.loads(text, object_pairs_hook=pairs, parse_float=finite_float, parse_constant=bad_constant)
        validate(result)
    except RecursionError as exc:
        raise ValueError("task JSON exceeds parser nesting limit") from exc
    return result
