"""Canonical, source-derived task contracts.

This module is intentionally substrate-engine free.  It parses captured Python source into a
versioned type algebra and task contract without importing or evaluating annotation targets.
The retained callable compiler is a direct contract/security witness, not a production
registration or run-path ingress.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import json
import keyword
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TypeAlias, TypeGuard, cast

from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.identity_json import (
    canonical_json_bytes,
    canonical_json_digest,
    freeze_json_value,
    thaw_json_value,
)
from shepherd_dialect.workspace_control.task_symbols import (
    SEMANTIC_SYMBOLS,
    SourceSymbols,
    source_symbols,
    verify_final_bindings,
)

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
ParameterKind: TypeAlias = Literal[
    "positional_only",
    "positional_or_keyword",
    "variadic_positional",
    "keyword_only",
    "variadic_keyword",
]

TASK_CONTRACT_SCHEMA = "shepherd.task_contract.v3"
TYPE_NODE_SCHEMA = "shepherd.type_node.v2"
_GITREPO_GRANT_SCHEMA = "shepherd.workspace-control.gitrepo-grant.v1"

_PATH_SCOPED_GRANT_REJECTION = (
    "path-scoped grants are not part of the P-030 v0.2 claim; use ReadOnly or ReadWrite "
    "(sub-root GitRepo grants are target-spec / settlement-boundary internal only)"
)
_ALLOW_PATH_PREFIX_METADATA: ContextVar[bool] = ContextVar("_allow_path_prefix_metadata", default=False)


@contextlib.contextmanager
def _allow_path_prefix_metadata() -> Iterator[None]:
    """Private adoption-boundary escape shared with the authority grant fence."""
    token = _ALLOW_PATH_PREFIX_METADATA.set(True)
    try:
        yield
    finally:
        _ALLOW_PATH_PREFIX_METADATA.reset(token)


def _canonical_bytes(value: Mapping[str, object]) -> bytes:
    return canonical_json_bytes(value, "task contract")


def _digest(value: Mapping[str, object]) -> str:
    return canonical_json_digest(value, "task contract")


@dataclass(frozen=True)
class CanonicalTypeNode:
    """One node in the spelling-independent task type algebra."""

    kind: Literal["name", "nominal", "generic", "union", "literal", "annotated"]
    symbol: str | None = None
    args: tuple[CanonicalTypeNode, ...] = ()
    literal_values: tuple[JsonScalar, ...] = ()
    metadata: tuple[Mapping[str, JsonValue], ...] = ()
    schema: str = TYPE_NODE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != TYPE_NODE_SCHEMA:
            raise ValueError(f"unsupported type-node schema: {self.schema!r}")
        if any(not isinstance(arg, CanonicalTypeNode) for arg in self.args):
            raise TypeError("type arguments must be canonical type nodes")
        object.__setattr__(self, "args", tuple(self.args))
        object.__setattr__(self, "literal_values", tuple(self.literal_values))
        if self.kind == "name":
            if self.symbol not in SEMANTIC_SYMBOLS or self.args or self.literal_values or self.metadata:
                raise ValueError("name type node requires only a manifest semantic symbol")
        elif self.kind == "nominal":
            module, separator, qualname = (self.symbol or "").partition(":")
            if not separator or not all(part.isidentifier() for part in (*module.split("."), *qualname.split("."))):
                raise ValueError("nominal type node requires a module:qualname identity")
            if self.literal_values or self.metadata:
                raise ValueError("nominal type node permits only its symbol and type arguments")
        elif self.kind == "generic":
            if self.symbol not in SEMANTIC_SYMBOLS or not self.args or self.literal_values or self.metadata:
                raise ValueError("generic type node requires a manifest symbol and arguments")
            arity = {"builtins.list": 1, "builtins.set": 1, "builtins.dict": 2}
            if self.symbol != "builtins.tuple" and (self.symbol not in arity or len(self.args) != arity[self.symbol]):
                raise ValueError("generic type node has unsupported base or argument count")
            ellipses = [index for index, arg in enumerate(self.args) if arg.symbol == "typing.Ellipsis"]
            if ellipses and (self.symbol != "builtins.tuple" or len(self.args) != 2 or ellipses != [1]):
                raise ValueError("ellipsis is supported only in tuple[T, ...]")
        elif self.kind == "union":
            if self.symbol is not None or len(self.args) < 2 or self.literal_values or self.metadata:
                raise ValueError("union type node requires at least two arguments")
        elif self.kind == "literal":
            if self.symbol is not None or self.args or not self.literal_values or self.metadata:
                raise ValueError("literal type node requires literal values")
        elif self.kind == "annotated" and (
            self.symbol is not None or len(self.args) != 1 or not self.metadata or self.literal_values
        ):
            raise ValueError("annotated type node requires one base and metadata")
        elif self.kind not in {"name", "nominal", "generic", "union", "literal", "annotated"}:
            raise ValueError("unsupported type-node kind")
        for value in self.literal_values:
            if not _is_json_scalar(value):
                raise TypeError("type node literal values must be JSON scalars")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("type node literals must be finite")
        frozen_metadata = []
        for item in self.metadata:
            if not isinstance(item, Mapping):
                raise TypeError("type node metadata entries must be objects")
            frozen_metadata.append(freeze_json_value(item, "type node metadata"))
        object.__setattr__(self, "metadata", tuple(frozen_metadata))

    def to_json(self) -> dict[str, object]:
        payload: dict[str, object] = {"schema": self.schema, "kind": self.kind}
        if self.symbol is not None:
            payload["symbol"] = self.symbol
        if self.args:
            payload["args"] = [arg.to_json() for arg in self.args]
        if self.literal_values:
            payload["values"] = list(self.literal_values)
        if self.metadata:
            payload["metadata"] = [thaw_json_value(item) for item in self.metadata]
        return payload

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> CanonicalTypeNode:
        _require_exact_fields(value, {"schema", "kind", "symbol", "args", "values", "metadata"}, "type node")
        schema = value.get("schema")
        if schema != TYPE_NODE_SCHEMA:
            raise ValueError(f"unsupported type-node schema: {schema!r}")
        kind = value.get("kind")
        if kind not in {"name", "nominal", "generic", "union", "literal", "annotated"}:
            raise ValueError(f"unsupported type-node kind: {kind!r}")
        raw_args = value.get("args", [])
        if not isinstance(raw_args, list) or any(not isinstance(item, Mapping) for item in raw_args):
            raise TypeError("type node args must be objects")
        raw_values = value.get("values", [])
        if not isinstance(raw_values, list) or any(not _is_json_scalar(item) for item in raw_values):
            raise TypeError("type node values must be JSON scalars")
        raw_metadata = value.get("metadata", [])
        if not isinstance(raw_metadata, list) or any(not isinstance(item, Mapping) for item in raw_metadata):
            raise TypeError("type node metadata must be objects")
        symbol = value.get("symbol")
        if symbol is not None and not isinstance(symbol, str):
            raise TypeError("type node symbol must be a string or null")
        return cls(
            kind=kind,  # type: ignore[arg-type]
            symbol=symbol,
            args=tuple(cls.from_json(item) for item in raw_args),
            literal_values=tuple(raw_values),
            metadata=tuple(dict(item) for item in raw_metadata),
        )


@dataclass(frozen=True)
class TaskParameterContract:
    """One normalized parameter in a compiled task contract."""

    name: str
    kind: ParameterKind
    annotation: CanonicalTypeNode | None
    has_default: bool = False
    default: JsonValue = None
    grant: Mapping[str, JsonValue] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.isidentifier() or keyword.iskeyword(self.name):
            raise ValueError("task parameter name must be a Python parameter identifier")
        if type(self.has_default) is not bool:
            raise TypeError("task parameter has_default must be a boolean")
        if self.annotation is not None and not isinstance(self.annotation, CanonicalTypeNode):
            raise TypeError("task parameter annotation must be a canonical type node")
        if self.kind not in {
            "positional_only",
            "positional_or_keyword",
            "variadic_positional",
            "keyword_only",
            "variadic_keyword",
        }:
            raise ValueError(f"unsupported task parameter kind: {self.kind!r}")
        if self.kind in {"variadic_positional", "variadic_keyword"} and self.has_default:
            raise ValueError("variadic task parameters cannot have defaults")
        if not self.has_default and self.default is not None:
            raise ValueError("task parameter without a default must carry null")
        object.__setattr__(self, "default", freeze_json_value(self.default, "task parameter default"))
        if self.grant is not None:
            if not isinstance(self.grant, Mapping):
                raise TypeError("task parameter grant must be an object or null")
            clauses = self.grant.get("clauses")
            if not isinstance(clauses, list | tuple):
                raise TypeError("task parameter grant clauses must be objects")
            for clause in clauses:
                if not isinstance(clause, Mapping):
                    raise TypeError("task parameter grant clauses must be objects")
                if clause.get("mutates") is not None and type(clause["mutates"]) is not bool:
                    raise TypeError("task parameter grant mutates must be a boolean or null")
            object.__setattr__(self, "grant", freeze_json_value(self.grant, "task parameter grant"))

    def to_json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "kind": self.kind,
            "annotation": None if self.annotation is None else self.annotation.to_json(),
            "has_default": self.has_default,
        }
        if self.has_default:
            payload["default"] = thaw_json_value(self.default)
        if self.grant is not None:
            payload["grant"] = thaw_json_value(self.grant)
        return payload

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> TaskParameterContract:
        _require_exact_fields(
            value,
            {"name", "kind", "annotation", "has_default", "default", "grant"},
            "task parameter",
        )
        name = value.get("name")
        kind = value.get("kind")
        has_default = value.get("has_default")
        if not isinstance(name, str) or not name:
            raise TypeError("task parameter name must be a non-empty string")
        if not isinstance(kind, str):
            raise TypeError("task parameter kind must be a string")
        if not isinstance(has_default, bool):
            raise TypeError("task parameter has_default must be a boolean")
        raw_annotation = value.get("annotation")
        if raw_annotation is not None and not isinstance(raw_annotation, Mapping):
            raise TypeError("task parameter annotation must be an object or null")
        raw_grant = value.get("grant")
        if raw_grant is not None and not isinstance(raw_grant, Mapping):
            raise TypeError("task parameter grant must be an object or null")
        return cls(
            name=name,
            kind=kind,  # type: ignore[arg-type]
            annotation=None if raw_annotation is None else CanonicalTypeNode.from_json(raw_annotation),
            has_default=has_default,
            default=value.get("default"),  # type: ignore[arg-type]
            grant=None if raw_grant is None else dict(raw_grant),
        )


@dataclass(frozen=True)
class CompiledTaskContract:
    """The versioned task-intrinsic contract compiled from captured source."""

    module: str
    entrypoint: str
    parameters: tuple[TaskParameterContract, ...]
    return_type: CanonicalTypeNode | None
    docstring: str
    intrinsic_policy: Mapping[str, JsonValue] = field(default_factory=dict)
    schema: str = TASK_CONTRACT_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != TASK_CONTRACT_SCHEMA:
            raise ValueError(f"unsupported task-contract schema: {self.schema!r}")
        if not self.module or not self.entrypoint:
            raise ValueError("task contract module and entrypoint must be non-empty")
        if any(not isinstance(parameter, TaskParameterContract) for parameter in self.parameters):
            raise TypeError("task contract parameters must be canonical parameter records")
        object.__setattr__(self, "parameters", tuple(self.parameters))
        if len({parameter.name for parameter in self.parameters}) != len(self.parameters):
            raise ValueError("task contract parameter names must be unique")
        kinds = ("positional_only", "positional_or_keyword", "variadic_positional", "keyword_only", "variadic_keyword")
        last_kind = -1
        variadics: set[str] = set()
        positional_default = False
        for parameter in self.parameters:
            rank = kinds.index(parameter.kind)
            if rank < last_kind:
                raise ValueError("task contract parameters are out of order")
            last_kind = rank
            if parameter.kind in {"variadic_positional", "variadic_keyword"}:
                if parameter.kind in variadics:
                    raise ValueError("task contract contains repeated variadic parameters")
                variadics.add(parameter.kind)
            if rank < kinds.index("variadic_positional"):
                if positional_default and not parameter.has_default:
                    raise ValueError("required positional parameter follows a default")
                positional_default = parameter.has_default
        if not isinstance(self.intrinsic_policy, Mapping):
            raise TypeError("task contract intrinsic_policy must be an object")
        object.__setattr__(
            self,
            "intrinsic_policy",
            freeze_json_value(self.intrinsic_policy, "task contract intrinsic_policy"),
        )

    def to_json(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "module": self.module,
            "entrypoint": self.entrypoint,
            "parameters": [parameter.to_json() for parameter in self.parameters],
            "return_type": None if self.return_type is None else self.return_type.to_json(),
            "docstring": self.docstring,
            "intrinsic_policy": thaw_json_value(self.intrinsic_policy),
        }

    @property
    def canonical_bytes(self) -> bytes:
        return _canonical_bytes(self.to_json())

    @property
    def digest(self) -> str:
        return _digest(self.to_json())

    @classmethod
    def from_json(cls, value: Mapping[str, object]) -> CompiledTaskContract:
        _require_exact_fields(
            value,
            {"schema", "module", "entrypoint", "parameters", "return_type", "docstring", "intrinsic_policy"},
            "task contract",
        )
        if value.get("schema") != TASK_CONTRACT_SCHEMA:
            raise ValueError(f"unsupported task-contract schema: {value.get('schema')!r}")
        module = value.get("module")
        entrypoint = value.get("entrypoint")
        docstring = value.get("docstring")
        raw_parameters = value.get("parameters")
        raw_return = value.get("return_type")
        raw_policy = value.get("intrinsic_policy")
        if not isinstance(module, str) or not isinstance(entrypoint, str) or not isinstance(docstring, str):
            raise TypeError("task contract module, entrypoint, and docstring must be strings")
        if not isinstance(raw_parameters, list) or any(not isinstance(item, Mapping) for item in raw_parameters):
            raise TypeError("task contract parameters must be objects")
        if raw_return is not None and not isinstance(raw_return, Mapping):
            raise TypeError("task contract return_type must be an object or null")
        if not isinstance(raw_policy, Mapping):
            raise TypeError("task contract intrinsic_policy must be an object")
        return cls(
            module=module,
            entrypoint=entrypoint,
            parameters=tuple(TaskParameterContract.from_json(item) for item in raw_parameters),
            return_type=None if raw_return is None else CanonicalTypeNode.from_json(raw_return),
            docstring=docstring,
            intrinsic_policy=dict(raw_policy),
        )


def compile_task_contract_from_callable(task_body: Callable[..., Any]) -> CompiledTaskContract:
    """Locate callable source and compile it through the canonical AST path."""
    plain = inspect.unwrap(task_body)
    module = getattr(plain, "__module__", "")
    qualname = getattr(plain, "__qualname__", "")
    if not module or not qualname or "<locals>" in qualname or "." in qualname:
        raise TaskRegistrationError("task callable must be one top-level function with a stable source location")
    source_file = inspect.getsourcefile(plain)
    if source_file is None:
        raise TaskRegistrationError(f"task callable {qualname!r} has no readable source file")
    try:
        source = Path(source_file).read_text(encoding="utf-8")
    except OSError as exc:
        raise TaskRegistrationError(f"task callable source {source_file!r} is not readable") from exc
    return compile_task_contract_from_source(module_name=module, qualname=qualname, source_text=source)


def compile_task_contract_from_source(
    *,
    module_name: str,
    qualname: str,
    source_text: str,
    intrinsic_policy: Mapping[str, JsonValue] | None = None,
) -> CompiledTaskContract:
    """Compile one top-level function contract without importing or evaluating user code."""
    if not module_name or not qualname or "." in qualname:
        raise TaskRegistrationError("task contract entrypoint must be one top-level function")
    try:
        tree = ast.parse(source_text, filename=f"<shepherd-task:{module_name}>")
    except SyntaxError as exc:
        raise TaskRegistrationError(f"task source {module_name!r} is not valid Python") from exc
    entrypoints = [
        node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == qualname
    ]
    if len(entrypoints) != 1:
        class_match = any(isinstance(node, ast.ClassDef) and node.name == qualname for node in tree.body)
        if class_match:
            raise TaskRegistrationError("class task entrypoints are not supported; use a top-level function")
        raise TaskRegistrationError(f"task source {module_name}:{qualname} must define exactly one top-level function")
    entrypoint = entrypoints[0]
    symbols, final_symbols = source_symbols(tree, module_name, entrypoint)
    parameters = _compile_parameters(entrypoint.args, symbols)
    return_type = _compile_annotation(entrypoint.returns, symbols, field_name="return")
    verify_final_bindings(symbols, final_symbols)
    return CompiledTaskContract(
        module=module_name,
        entrypoint=qualname,
        parameters=parameters,
        return_type=return_type,
        docstring=(ast.get_docstring(entrypoint, clean=True) or "").replace("\r\n", "\n").replace("\r", "\n"),
        intrinsic_policy=dict(intrinsic_policy or {}),
    )


def _compile_parameters(arguments: ast.arguments, symbols: SourceSymbols) -> tuple[TaskParameterContract, ...]:
    positional = [*arguments.posonlyargs, *arguments.args]
    default_offset = len(positional) - len(arguments.defaults)
    default_by_name = {
        parameter.arg: default
        for parameter, default in zip(positional[default_offset:], arguments.defaults, strict=True)
    }
    out: list[TaskParameterContract] = []
    for index, parameter in enumerate(positional):
        out.append(
            _compile_parameter(
                parameter,
                kind="positional_only" if index < len(arguments.posonlyargs) else "positional_or_keyword",
                default=default_by_name.get(parameter.arg),
                symbols=symbols,
            )
        )
    if arguments.vararg is not None:
        out.append(_compile_parameter(arguments.vararg, kind="variadic_positional", default=None, symbols=symbols))
    for parameter, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True):
        out.append(_compile_parameter(parameter, kind="keyword_only", default=default, symbols=symbols))
    if arguments.kwarg is not None:
        out.append(_compile_parameter(arguments.kwarg, kind="variadic_keyword", default=None, symbols=symbols))
    return tuple(out)


def _compile_parameter(
    parameter: ast.arg,
    *,
    kind: ParameterKind,
    default: ast.expr | None,
    symbols: SourceSymbols,
) -> TaskParameterContract:
    annotation = _compile_annotation(parameter.annotation, symbols, field_name=parameter.arg)
    grant = _parameter_grant(annotation, parameter_name=parameter.arg)
    has_default = default is not None
    return TaskParameterContract(
        name=parameter.arg,
        kind=kind,
        annotation=annotation,
        has_default=has_default,
        # has_default is true exactly when the AST expression is present.
        default=_compile_default(cast("ast.expr", default), parameter.arg) if has_default else None,
        grant=grant,
    )


def _compile_annotation(
    node: ast.expr | None,
    symbols: SourceSymbols,
    *,
    field_name: str,
) -> CanonicalTypeNode | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            parsed = ast.parse(node.value, mode="eval").body
        except SyntaxError as exc:
            raise TaskRegistrationError(f"task annotation for {field_name!r} is not valid Python") from exc
        return _compile_annotation(parsed, symbols, field_name=field_name)
    if isinstance(node, ast.Constant) and node.value is None:
        return CanonicalTypeNode(kind="name", symbol="builtins.NoneType")
    if isinstance(node, ast.Constant) and node.value is Ellipsis:
        return CanonicalTypeNode(kind="name", symbol="typing.Ellipsis")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        members = _flatten_union(node, symbols, field_name)
        unique = {json.dumps(item.to_json(), sort_keys=True, separators=(",", ":")): item for item in members}
        if len(unique) < 2:
            return next(iter(unique.values()))
        return CanonicalTypeNode(kind="union", args=tuple(unique[key] for key in sorted(unique)))
    resolved = symbols.resolve(node)
    if resolved is not None:
        return CanonicalTypeNode(kind="nominal" if ":" in resolved else "name", symbol=resolved)
    if isinstance(node, ast.Subscript):
        root = symbols.resolve(node.value)
        if root is None:
            raise TaskRegistrationError(
                f"task annotation for {field_name!r} uses unresolved generic {ast.unparse(node.value)!r}"
            )
        args = tuple(node.slice.elts) if isinstance(node.slice, ast.Tuple) else (node.slice,)
        if root == "typing.Optional":
            if len(args) != 1:
                raise TaskRegistrationError("typing.Optional requires exactly one argument")
            base = _require_annotation(args[0], symbols, field_name)
            none = CanonicalTypeNode(kind="name", symbol="builtins.NoneType")
            return _canonical_union((base, none))
        if root == "typing.Union":
            if len(args) < 2:
                raise TaskRegistrationError("typing.Union requires at least two arguments")
            return _canonical_union(tuple(_require_annotation(arg, symbols, field_name) for arg in args))
        if root == "typing.Literal":
            values = tuple(_literal_scalar(arg, f"Literal metadata for {field_name}") for arg in args)
            return CanonicalTypeNode(kind="literal", literal_values=values)
        if root in {"shepherd.May", "typing.Annotated"}:
            if len(args) < 2:
                raise TaskRegistrationError(f"{root} requires a base type and metadata")
            base = _require_annotation(args[0], symbols, field_name)
            metadata = tuple(_compile_annotation_metadata(arg, symbols, field_name) for arg in args[1:])
            return CanonicalTypeNode(kind="annotated", args=(base,), metadata=metadata)
        return CanonicalTypeNode(
            kind="nominal" if ":" in root else "generic",
            symbol=root,
            args=tuple(_require_annotation(arg, symbols, field_name) for arg in args),
        )
    raise TaskRegistrationError(
        f"task annotation for {field_name!r} is unsupported or unresolved: {ast.unparse(node)!r}"
    )


def _flatten_union(node: ast.expr, symbols: SourceSymbols, field_name: str) -> tuple[CanonicalTypeNode, ...]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return (*_flatten_union(node.left, symbols, field_name), *_flatten_union(node.right, symbols, field_name))
    return (_require_annotation(node, symbols, field_name),)


def _canonical_union(args: Sequence[CanonicalTypeNode]) -> CanonicalTypeNode:
    flattened: list[CanonicalTypeNode] = []
    for arg in args:
        flattened.extend(arg.args if arg.kind == "union" else (arg,))
    unique = {json.dumps(item.to_json(), sort_keys=True, separators=(",", ":")): item for item in flattened}
    if len(unique) < 2:
        return next(iter(unique.values()))
    return CanonicalTypeNode(kind="union", args=tuple(unique[key] for key in sorted(unique)))


def _require_annotation(node: ast.expr, symbols: SourceSymbols, field_name: str) -> CanonicalTypeNode:
    compiled = _compile_annotation(node, symbols, field_name=field_name)
    assert compiled is not None
    return compiled


def _compile_annotation_metadata(
    node: ast.expr,
    symbols: SourceSymbols,
    field_name: str,
) -> Mapping[str, JsonValue]:
    resolved = symbols.resolve(node)
    if resolved == "shepherd.ReadOnly":
        return {"kind": "gitrepo_grant", "profile": "readonly"}
    if resolved == "shepherd.ReadWrite":
        return {"kind": "gitrepo_grant", "profile": "readwrite"}
    if isinstance(node, ast.Call) and symbols.resolve(node.func) == "shepherd.GitRepoPath":
        if not _ALLOW_PATH_PREFIX_METADATA.get():
            raise TaskRegistrationError(_PATH_SCOPED_GRANT_REJECTION)
        if len(node.args) != 1 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            raise TaskRegistrationError("GitRepoPath(...) requires exactly one string path_prefix argument")
        path_prefix = node.args[0].value
        parsed = PurePosixPath(path_prefix)
        if not path_prefix or parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
            raise TaskRegistrationError("GitRepoPath path_prefix must be a normalized relative POSIX path")
        binding_ref = "workspace"
        mutates: bool | None = True
        for keyword in node.keywords:
            if keyword.arg is None:
                raise TaskRegistrationError("GitRepoPath(...) does not support **kwargs")
            if keyword.arg == "binding_ref":
                if not isinstance(keyword.value, ast.Constant) or not isinstance(keyword.value.value, str):
                    raise TaskRegistrationError("GitRepoPath binding_ref must be a string literal")
                binding_ref = keyword.value.value
            elif keyword.arg == "mutates":
                if not isinstance(keyword.value, ast.Constant) or not (
                    isinstance(keyword.value.value, bool) or keyword.value.value is None
                ):
                    raise TaskRegistrationError("GitRepoPath mutates must be a boolean or None literal")
                mutates = keyword.value.value
            else:
                raise TaskRegistrationError(f"GitRepoPath(...) does not support keyword {keyword.arg!r}")
        return {
            "kind": "gitrepo_grant",
            "profile": "path",
            "binding_ref": binding_ref,
            "path_prefix": path_prefix,
            "mutates": mutates,
        }
    if isinstance(node, ast.Constant) and _is_json_scalar(node.value):
        return {"kind": "literal", "value": node.value}
    raise TaskRegistrationError(f"unsupported GitRepo May grant: {ast.unparse(node)}")


def _parameter_grant(
    annotation: CanonicalTypeNode | None,
    *,
    parameter_name: str,
) -> Mapping[str, JsonValue] | None:
    if annotation is None:
        return None
    grant_metadata: Mapping[str, JsonValue] | None = None
    base = annotation
    if annotation.kind == "annotated":
        base = annotation.args[0]
        grants = [item for item in annotation.metadata if item.get("kind") == "gitrepo_grant"]
        if len(grants) > 1:
            raise TaskRegistrationError("May[GitRepo, ...] supports exactly one GitRepo grant")
        if grants:
            grant_metadata = grants[0]
    if base.kind != "name" or base.symbol != "shepherd.GitRepo":
        if grant_metadata is not None:
            raise TaskRegistrationError("GitRepo grant metadata must annotate shepherd.GitRepo")
        return None
    profile = None if grant_metadata is None else grant_metadata.get("profile")
    clause: dict[str, JsonValue] = {
        "binding_ref": "workspace" if grant_metadata is None else grant_metadata.get("binding_ref", "workspace")
    }
    if profile == "readonly":
        clause["mutates"] = False
    elif profile == "path" and grant_metadata is not None:
        clause["path_prefix"] = grant_metadata.get("path_prefix")
        clause["mutates"] = grant_metadata.get("mutates")
    return {
        "schema": _GITREPO_GRANT_SCHEMA,
        "grant_ref": f"signature:{parameter_name}",
        "clauses": [clause],
    }


def _compile_default(node: ast.expr, field_name: str) -> JsonValue:
    try:
        value = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError) as exc:
        raise TaskRegistrationError(f"task default for {field_name!r} must be a bounded literal") from exc
    return _normalize_literal(value, f"task default for {field_name!r}", depth=0)


def _normalize_literal(value: object, field_name: str, *, depth: int) -> JsonValue:
    if depth > 8:
        raise TaskRegistrationError(f"{field_name} exceeds the maximum literal nesting depth")
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TaskRegistrationError(f"{field_name} must contain only finite floats")
        return value
    if isinstance(value, bytes):
        return {"$bytes_hex": value.hex()}
    if isinstance(value, tuple | list):
        return [_normalize_literal(item, field_name, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TaskRegistrationError(f"{field_name} mapping keys must be strings")
        return {key: _normalize_literal(item, field_name, depth=depth + 1) for key, item in value.items()}
    raise TaskRegistrationError(f"{field_name} contains unsupported literal type {type(value).__name__}")


def _literal_scalar(node: ast.expr, field_name: str) -> JsonScalar:
    if isinstance(node, ast.Constant) and _is_json_scalar(node.value):
        if isinstance(node.value, float) and not math.isfinite(node.value):
            raise TaskRegistrationError(f"{field_name} must contain only finite floats")
        return node.value
    raise TaskRegistrationError(f"{field_name} must be a JSON scalar literal")


def _is_json_scalar(value: object) -> TypeGuard[JsonScalar]:
    return value is None or isinstance(value, str | int | float | bool)


def _require_exact_fields(value: Mapping[str, object], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{label} has unsupported field(s): {', '.join(unknown)}")


__all__ = [
    "TASK_CONTRACT_SCHEMA",
    "TYPE_NODE_SCHEMA",
    "CanonicalTypeNode",
    "CompiledTaskContract",
    "TaskParameterContract",
    "compile_task_contract_from_callable",
    "compile_task_contract_from_source",
]
