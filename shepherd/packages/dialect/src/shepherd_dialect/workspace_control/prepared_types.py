"""Pure type algebra for the first prepared profile; declarations convey no custody."""

from __future__ import annotations

from dataclasses import dataclass

from shepherd_dialect.workspace_control._prepared_json import array, canonical_bytes, fields, read_json, record
from shepherd_dialect.workspace_control.task_values import decode_value, encode_value

PREPARED_TYPE_SCHEMA = "shepherd.type_node.v3"
MAX_TYPE_DEPTH = 16
_NAMES = {
    "builtins.NoneType",
    "builtins.bool",
    "builtins.int",
    "builtins.float",
    "builtins.str",
    "builtins.list",
    "builtins.tuple",
    "builtins.dict",
}
_GRANT_METADATA = (
    {"kind": "gitrepo_grant", "profile": "readonly"},
    {"kind": "gitrepo_grant", "profile": "readwrite"},
)


def _name(symbol: str) -> dict[str, object]:
    return {"schema": PREPARED_TYPE_SCHEMA, "kind": "name", "symbol": symbol}


def validate_type(value: object, *, allow_handle: bool = False) -> None:
    """Validate canonical shape and supported meaning at every type ingress."""
    canonical_bytes(value)
    _validate(value, 0, allow_handle=allow_handle)


def _validate(value: object, depth: int, *, allow_handle: bool = False) -> None:
    if depth > MAX_TYPE_DEPTH:
        raise ValueError("prepared type exceeds nesting limit")
    node = record(value)
    if node.get("schema") != PREPARED_TYPE_SCHEMA:
        raise ValueError("unsupported prepared type schema")
    kind = node.get("kind")
    if kind == "name":
        fields(node, {"schema", "kind", "symbol"})
        if type(node["symbol"]) is not str or node["symbol"] not in _NAMES:
            raise ValueError("unsupported prepared base type")
    elif kind == "generic":
        fields(node, {"schema", "kind", "symbol", "args"})
        symbol = node["symbol"]
        args = array(node["args"])
        if type(symbol) is not str or symbol not in {"builtins.list", "builtins.tuple", "builtins.dict"}:
            raise ValueError("unsupported prepared generic base")
        if (symbol == "builtins.list" and len(args) != 1) or (symbol == "builtins.dict" and len(args) != 2):
            raise ValueError("prepared generic has invalid arity")
        # tuple[()] is the empty fixed tuple; bare tuple uses the name node.
        for index, arg in enumerate(args):
            if arg == _name("typing.Ellipsis"):
                if symbol != "builtins.tuple" or len(args) != 2 or index != 1:
                    raise ValueError("ellipsis requires tuple[T, ...]")
            else:
                _validate(arg, depth + 1)
        if symbol == "builtins.dict" and args[0] != _name("builtins.str"):
            raise ValueError("prepared dictionary keys must be strings")
    elif kind == "union":
        fields(node, {"schema", "kind", "args"})
        args = array(node["args"])
        if len(args) < 2:
            raise ValueError("canonical union requires at least two members")
        for arg in args:
            if record(arg).get("kind") == "union":
                raise ValueError("canonical union must be flattened")
            _validate(arg, depth + 1)
        _require_canonical_members(args)
    elif kind == "literal":
        fields(node, {"schema", "kind", "values"})
        values = array(node["values"])
        if not values:
            raise ValueError("empty literal refuses")
        for item in values:
            decoded = decode_value(item)
            if type(decoded) not in (type(None), bool, int, float, str):
                raise ValueError("literal requires tagged scalars")
        _require_canonical_members(values)
    elif kind == "annotated":
        fields(node, {"schema", "kind", "args", "metadata"})
        metadata = array(node["metadata"])
        if (
            not allow_handle
            or node["args"] != [_name("shepherd.GitRepo")]
            or metadata not in [[item] for item in _GRANT_METADATA]
        ):
            raise ValueError("only a top-level GitRepo parameter accepts supported grant metadata")
        # Exact field/scalar validation preceded equality; no truthy/coercible descriptors.
    else:
        raise ValueError("unsupported prepared type kind")


def _require_canonical_members(values: list[object]) -> None:
    encoded = [canonical_bytes(value) for value in values]
    if encoded != sorted(set(encoded)):
        raise ValueError("type members must be unique and canonically ordered")


def normalize_type(value: object, *, allow_handle: bool = False) -> dict[str, object]:
    """Canonicalize inert producer declarations; readers never silently normalize types."""
    canonical_bytes(value)
    normalized = _normalize(value, 0)
    validate_type(normalized, allow_handle=allow_handle)
    return normalized


def _normalize(value: object, depth: int) -> dict[str, object]:
    if depth > MAX_TYPE_DEPTH:
        raise ValueError("prepared type exceeds nesting limit")
    node = dict(record(value))
    if node.get("schema") != PREPARED_TYPE_SCHEMA:
        raise ValueError("unsupported prepared type schema")
    kind = node.get("kind")
    if "args" in node:
        node["args"] = [_normalize(arg, depth + 1) for arg in array(node["args"])]
    if kind == "union":
        fields(node, {"schema", "kind", "args"})
        if not array(node["args"]):
            raise ValueError("empty union refuses")
        members: list[object] = []
        for arg in array(node["args"]):
            child = record(arg)
            members.extend(array(child["args"]) if child.get("kind") == "union" else [child])
        unique = {canonical_bytes(item): item for item in members}
        ordered = [unique[key] for key in sorted(unique)]
        if len(ordered) == 1:
            return record(ordered[0])
        node["args"] = ordered
    elif kind == "literal":
        fields(node, {"schema", "kind", "values"})
        unique = {canonical_bytes(item): item for item in array(node["values"])}
        node["values"] = [unique[key] for key in sorted(unique)]
    elif kind == "annotated":
        fields(node, {"schema", "kind", "args", "metadata"})
        args = array(node["args"])
        if len(args) == 1 and record(args[0]).get("kind") == "annotated":
            child = record(args[0])
            node["args"] = child["args"]
            node["metadata"] = [*array(child["metadata"]), *array(node["metadata"])]
    return node


def parameter_grant(annotation: object, name: str) -> dict[str, object] | None:
    """Derive the descriptor from an admitted annotation, never from worker assertions."""
    validate_type(annotation, allow_handle=True)
    if record(annotation)["kind"] != "annotated":
        return None
    metadata = record(array(record(annotation)["metadata"])[0])
    return {
        "schema": "shepherd.workspace-control.gitrepo-grant.v1",
        "grant_ref": "signature:" + name,
        "clauses": [{"binding_ref": "workspace", "mutates": metadata["profile"] == "readwrite"}],
    }


def matches_type(annotation: object, value: object) -> bool:
    """Check exact structural values; this cannot check or construct runtime handles."""
    validate_type(annotation)
    encode_value(value)  # Exclude subclasses/user objects before inspecting builtin values.
    return _matches(record(annotation), value)


def _matches(node: dict[str, object], value: object) -> bool:
    kind = node["kind"]
    if kind == "name":
        return node["symbol"] == "builtins." + type(value).__name__
    if kind == "literal":
        return any(encode_value(value) == item for item in array(node["values"]))
    args = array(node["args"])
    if kind == "union":
        return any(_matches(record(arg), value) for arg in args)
    symbol = node["symbol"]
    if symbol == "builtins.list":
        return type(value) is list and all(_matches(record(args[0]), item) for item in value)
    if symbol == "builtins.dict":
        return type(value) is dict and all(_matches(record(args[1]), item) for item in value.values())
    if type(value) is not tuple:
        return False
    if len(args) == 2 and args[1] == _name("typing.Ellipsis"):
        return all(_matches(record(args[0]), item) for item in value)
    return len(args) == len(value) and all(_matches(record(arg), item) for arg, item in zip(args, value, strict=True))


@dataclass(frozen=True)
class PreparedType:
    """An immutable canonical v3 type, including validated top-level parameter metadata."""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        node = read_json(self.canonical_bytes)
        validate_type(node, allow_handle=True)
        if canonical_bytes(node) != self.canonical_bytes:
            raise ValueError("stored prepared type must be canonical")

    @classmethod
    def from_json(cls, value: object) -> PreparedType:
        return cls(canonical_bytes(value))

    def to_json(self) -> dict[str, object]:
        return record(read_json(self.canonical_bytes))
