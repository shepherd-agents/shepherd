"""Shared lowering of declaration parameters for the client and the confined worker."""

from __future__ import annotations

from typing import Any

from shepherd_dialect.workspace_control.prepared_types import PREPARED_TYPE_SCHEMA, normalize_type, parameter_grant
from shepherd_dialect.workspace_control.task_values import encode_value


def named_type(symbol: str) -> dict[str, Any]:
    return {"schema": PREPARED_TYPE_SCHEMA, "kind": "name", "symbol": symbol}


def annotated_repo(profile: str) -> dict[str, Any]:
    return {
        "schema": PREPARED_TYPE_SCHEMA,
        "kind": "annotated",
        "args": [named_type("shepherd.GitRepo")],
        "metadata": [{"kind": "gitrepo_grant", "profile": profile}],
    }


def declaration_parameter(
    name: str,
    annotation: dict[str, Any],
    *,
    kind: str = "positional_or_keyword",
    has_default: bool,
    default: object,
    bare_repo: str | None = "readwrite",
) -> dict[str, Any]:
    """Canonicalize one type and derive this binding's grant independently."""
    if annotation == named_type("shepherd.GitRepo"):
        if bare_repo is None:
            raise ValueError("GitRepo requires an admitted repository ceiling")
        annotation = annotated_repo(bare_repo)
    annotation = normalize_type(annotation, allow_handle=True)
    item: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "annotation": annotation,
        "has_default": has_default,
    }
    if has_default:
        item["default"] = encode_value(default)
    grant = parameter_grant(annotation, name)
    if grant is not None:
        item["grant"] = grant
    return item
