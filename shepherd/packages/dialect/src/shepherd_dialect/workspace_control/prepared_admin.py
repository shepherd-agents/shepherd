"""Pure canonical administrative records shared by prepared identity and admission.

This module validates JSON, identifiers, citations, dependency intent and client
provenance.  It has no storage, execution, filesystem, authority or ``vcs_core``
dependency; effectful registration records build on it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, cast

from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, fields, record
from shepherd_dialect.workspace_control.identities import TaskRef, coerce_exact_run_ref
from shepherd_dialect.workspace_control.task_wire import decode_task_json

REQUEST_BYTES = 8 * 1024 * 1024
PROFILE = "macos-cpython312-nochild.v2"
LINUX_PROFILE = "linux-glibc-cpython312-nochild.v1"
PROFILES = (PROFILE, LINUX_PROFILE)


def bounded_bytes(value: object, limit: int = REQUEST_BYTES) -> bytes:
    """Encode bounded canonical administrative JSON with exact builtin values."""
    budget = limit

    def check(item: object, depth: int) -> None:
        nonlocal budget
        budget -= 1
        if depth > 64 or budget < 0:
            raise ValueError("registration record exceeds structural limits")
        if type(item) is dict:
            for key, child in record(item).items():
                check(key, depth + 1)
                check(child, depth + 1)
        elif type(item) is list:
            for child in item:
                check(child, depth + 1)
        elif type(item) is str:
            budget -= len(item.encode("utf-8", errors="strict"))
        elif type(item) is float:
            if not math.isfinite(item):
                raise ValueError("registration numbers must be finite")
        elif type(item) is int:
            if item.bit_length() > 13_607:
                raise ValueError("registration integer exceeds digit limit")
        elif item is not None and type(item) is not bool:
            raise ValueError("registration records require exact JSON values")

    check(value, 0)
    result = bytearray()
    for chunk in json.JSONEncoder(
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).iterencode(value):
        encoded = chunk.encode("utf-8", errors="strict")
        if len(result) + len(encoded) > limit:
            raise ValueError("registration record exceeds byte limit")
        result.extend(encoded)
    return bytes(result)


def read_record(raw: bytes, limit: int = REQUEST_BYTES) -> dict[str, Any]:
    """Decode strict canonical administrative bytes without normalization."""
    if type(raw) is not bytes:
        raise ValueError("registration wire requires exact bytes")
    value = record(decode_task_json(raw, max_bytes=limit, max_depth=64))
    if bounded_bytes(value, limit) != raw:
        raise ValueError("registration record must have canonical bytes")
    return cast("dict[str, Any]", value)


def digest(raw: bytes) -> str:
    """Hash exact admitted canonical bytes."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def text(value: object, *, limit: int = 512) -> str:
    """Require bounded exact text at administrative identity slots."""
    if type(value) is not str or not 1 <= len(value.encode("utf-8")) <= limit or any(ord(c) < 32 for c in value):
        raise ValueError("invalid registration text identity")
    return value


def oid(value: object) -> None:
    """Require the current storage owner's exact Git OID spelling."""
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("expected exact Git OID")


def context(value: object) -> None:
    """Validate durable preparation context identity without creating it."""
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise ValueError("invalid registration context")


def entrypoint(value: object) -> None:
    """Validate an inert module/qualified-name declaration."""
    data = record(value)
    fields(data, {"module", "qualname"})
    for item in data.values():
        if not all(part.isidentifier() for part in text(item).split(".")):
            raise ValueError("entrypoint requires a module and qualified function name")


def task_id(value: object) -> str:
    """Validate an existing task identity without a mutable selector."""
    result = text(value)
    TaskRef(result)
    if "@" in result:
        raise ValueError("task identity cannot contain a version selector")
    return result


def dependencies(value: object) -> None:
    """Validate exact task dependency intent; resolution belongs to admission."""
    data = record(value)
    canonical_bytes(data)
    for alias, raw in data.items():
        if not text(alias) or "." in alias:
            raise ValueError("dependency aliases cannot contain dots")
        item = record(raw)
        fields(item, {"task_id", "selector"})
        task_id(item["task_id"])
        selector = text(item["selector"])
        if selector != "active":
            TaskRef(f"{item['task_id']}@{selector}")


def provenance(value: object) -> None:
    """Validate typed client citations without treating them as capture facts."""
    data = record(value)
    fields(data, {"produced_by_run", "derived_from", "source_identity"})
    canonical_bytes(data)
    if data["produced_by_run"] is not None:
        coerce_exact_run_ref(text(data["produced_by_run"]))
    if data["derived_from"] is not None:
        for parent in array(data["derived_from"]):
            TaskRef(text(parent))
            if "@" not in cast("str", parent):
                raise ValueError("derivation requires an exact task version")
    if data["source_identity"] is not None:
        source = text(data["source_identity"])
        match = re.fullmatch(r"world:([0-9a-f]{40}):path:(.+)", source)
        if match is None or any(p in {"", ".", ".."} for p in match[2].split("/")):
            raise ValueError("source identity must cite an exact world and relative path")


def policy(value: object) -> None:
    """Validate the first-profile host-selected intrinsic ceiling."""
    if canonical_bytes(value) not in (b"{}", b'{"may_default":"ReadOnly"}', b'{"may_default":"ReadWrite"}'):
        raise ValueError("unsupported first-profile intrinsic policy")


__all__ = [
    "LINUX_PROFILE",
    "PROFILE",
    "PROFILES",
    "REQUEST_BYTES",
    "bounded_bytes",
    "context",
    "dependencies",
    "digest",
    "entrypoint",
    "oid",
    "policy",
    "provenance",
    "read_record",
    "task_id",
    "text",
]
