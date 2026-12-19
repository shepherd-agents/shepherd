"""Immutable provider instructions and their trusted, source-checked stub spelling.

Only exact built-in data crosses the wire. The decorator reads the syntax of an
already trusted application file. It never imports source or asks Python to
evaluate deferred annotations. Use AgentSpec directly when source is unavailable.
"""

from __future__ import annotations

import ast
import inspect
import symtable
import sys
import types
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, get_args, get_origin

from shepherd_runtime.nucleus import GitRepo

from shepherd_dialect.workspace_control._declaration_types import annotated_repo, declaration_parameter, named_type
from shepherd_dialect.workspace_control._grant_values import ReadOnly, ReadWrite, TaskRepo, grant_profile
from shepherd_dialect.workspace_control._prepared_json import (
    MAX_COLLECTION,
    canonical_bytes,
    fields,
    read_json,
    record,
)
from shepherd_dialect.workspace_control.agent_contract import AGENT_SCHEMA, AGENT_VALUE_TYPES, validate_agent_contract
from shepherd_dialect.workspace_control.prepared_contracts import (
    PREPARED_CONTRACT_SCHEMA,
    PreparedTaskContract,
    derive_prepared_ceiling_from_parameters,
)
from shepherd_dialect.workspace_control.task_values import TASK_VALUE_SCHEMA, encode_value

if TYPE_CHECKING:
    from collections.abc import Callable

_REPOSITORIES = {"GitRepo": GitRepo, "TaskRepo": TaskRepo}
_MARKERS = {"ReadOnly": ReadOnly, "ReadWrite": ReadWrite}
_NONE = named_type("builtins.NoneType")


def _type(value: object) -> dict[str, Any]:
    for name, scalar in AGENT_VALUE_TYPES.items():
        if value is scalar:
            return named_type("builtins." + name)
    if value is GitRepo or value is TaskRepo:
        return named_type("shepherd.GitRepo")
    if get_origin(value) is Annotated:
        args = get_args(value)
        if len(args) == 2 and (args[0] is GitRepo or args[0] is TaskRepo):
            return annotated_repo(grant_profile(args[1]))
    raise ValueError("unsupported agent parameter type, use a builtin value type or a GitRepo grant")


@dataclass(frozen=True, init=False, slots=True)
class AgentSpec:
    """A validated provider task. The name and contract are independent of source location."""

    name: str
    contract: PreparedTaskContract

    def __init__(
        self,
        *,
        name: str,
        instructions: str,
        parameters: dict[str, object],
        defaults: dict[str, object] | None = None,
    ) -> None:
        parameters = record(parameters)
        defaults = {} if defaults is None else record(defaults)
        if len(parameters) > MAX_COLLECTION or len(defaults) > len(parameters) or defaults.keys() - parameters.keys():
            raise ValueError("invalid agent parameter count or unknown default")
        if type(instructions) is not str:
            raise ValueError("agent instructions require exact text")
        items = [
            declaration_parameter(key, _type(annotation), has_default=key in defaults, default=defaults.get(key))
            for key, annotation in parameters.items()
        ]
        contract = PreparedTaskContract.from_json(
            {
                "schema": PREPARED_CONTRACT_SCHEMA,
                "value_schema": TASK_VALUE_SCHEMA,
                "parameters": items,
                "docstring": instructions.replace("\r\n", "\n").replace("\r", "\n"),
                "return_type": _NONE,
                "intrinsic_policy": derive_prepared_ceiling_from_parameters(items)[0],
            }
        )
        validate_agent_contract(name, contract)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "contract", contract)

    @classmethod
    def from_contract(cls, name: str, contract: PreparedTaskContract) -> AgentSpec:
        """Read an exact persisted contract and independently check the agent profile."""
        validate_agent_contract(name, contract)
        result = object.__new__(cls)
        object.__setattr__(result, "name", name)
        object.__setattr__(result, "contract", contract)
        return result

    @classmethod
    def from_json(cls, value: object) -> AgentSpec:
        """Decode bounded builtin data without type lookup or annotation evaluation."""
        data = record(read_json(canonical_bytes(value)))
        fields(data, {"schema", "name", "contract"})
        if data["schema"] != AGENT_SCHEMA or type(data["name"]) is not str:
            raise ValueError("invalid agent declaration")
        return cls.from_contract(data["name"], PreparedTaskContract.from_json(data["contract"]))

    @classmethod
    def from_bytes(cls, raw: bytes) -> AgentSpec:
        """Require the unique canonical encoding, rejecting duplicate fields and trailing data."""
        result = cls.from_json(read_json(raw))
        if result.canonical_bytes != raw:
            raise ValueError("agent declaration requires canonical bytes")
        return result

    def to_json(self) -> dict[str, object]:
        return {"schema": AGENT_SCHEMA, "name": self.name, "contract": self.contract.to_json()}

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())


def _symbol(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and expr.value.id in {"sp", "shepherd"}:
        return expr.attr
    raise ValueError("unsupported agent annotation spelling")


def _annotation(expr: ast.expr | None, namespace: dict[str, Any]) -> object:
    # Validate known spellings against the trusted application's imported globals.
    # Never traverse attributes of user values or evaluate deferred expressions.
    # A locally shadowed annotation without an unambiguous public binding is unsupported.
    supported = {**AGENT_VALUE_TYPES, **_REPOSITORIES, **_MARKERS, "May": Annotated}
    if expr is not None:
        for node in ast.walk(expr):
            if isinstance(node, ast.Name):
                if node.id in ("sp", "shepherd"):
                    if node.id not in namespace or namespace[node.id] is not sys.modules.get("shepherd"):
                        raise ValueError("unverifiable Shepherd import")
                elif (
                    node.id not in supported
                    or namespace.get(node.id, AGENT_VALUE_TYPES.get(node.id)) is not supported[node.id]
                ):
                    raise ValueError("unsupported or shadowed name in agent declaration")

    if expr is not None:
        if isinstance(expr, ast.Subscript) and _symbol(expr.value) == "May" and isinstance(expr.slice, ast.Tuple):
            if len(expr.slice.elts) == 2:
                repo, grant = map(_symbol, expr.slice.elts)
                if repo in _REPOSITORIES and grant in _MARKERS:
                    return Annotated[_REPOSITORIES[repo], _MARKERS[grant]]
        elif isinstance(expr, ast.Name) and expr.id in AGENT_VALUE_TYPES:
            return AGENT_VALUE_TYPES[expr.id]
        elif _symbol(expr) in _REPOSITORIES:
            return _REPOSITORIES[_symbol(expr)]
    raise ValueError("expected a builtin value type or a repository annotation")


def _check_annotation_scope(stub: ast.FunctionDef, source: str, filename: str) -> None:
    # Postponed annotations need not appear in co_freevars, even when a parent
    # binds GitRepo to a read-only grant. Check lexical bindings in the same
    # source as the AST without reading frames, locals or deferred annotations.
    names = {
        node.id
        for arg in stub.args.args
        if arg.annotation is not None
        for node in ast.walk(arg.annotation)
        if isinstance(node, ast.Name)
    }
    module = symtable.symtable(source, filename, "exec")
    stack: list[tuple[symtable.SymbolTable, tuple[symtable.SymbolTable, ...]]] = [(module, ())]
    while stack:
        scope, parents = stack.pop()
        if scope.get_type() == "function" and scope.get_lineno() == stub.lineno and scope.get_name() == stub.name:
            for parent in parents:
                for name in names.intersection(parent.get_identifiers()):
                    if parent.lookup(name).is_local():
                        raise ValueError(f"shadowed agent annotation name {name!r} in enclosing scope")
            return
        enclosing = parents if scope is module else (*parents, scope)
        stack.extend((child, enclosing) for child in scope.get_children())
    raise ValueError("cannot verify agent annotation scope")


def _stub(fn: types.FunctionType) -> AgentSpec:
    if fn.__closure__ or fn.__dict__ or fn.__kwdefaults__ or not fn.__doc__:
        raise ValueError("require a documented, undecorated agent stub")
    code = fn.__code__
    lines, _ = inspect.findsource(fn)
    source = "".join(lines)
    matches = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef)
        and node.name == fn.__name__ == code.co_name
        and len(node.decorator_list) == 1
        and node.decorator_list[0].lineno == code.co_firstlineno
    ]
    if len(matches) != 1:
        raise ValueError("an agent stub must have one unambiguous source definition")
    stub = matches[0]
    args = stub.args
    if (
        _symbol(stub.decorator_list[0]) != "agent"
        or bool(getattr(stub, "type_params", ()))
        or args.posonlyargs
        or args.vararg
        or args.kwarg
        or args.kwonlyargs
        or tuple(arg.arg for arg in args.args) != code.co_varnames[: code.co_argcount]
        or not isinstance(stub.returns, ast.Constant)
        or stub.returns.value is not None
        or ast.get_docstring(stub) != inspect.cleandoc(fn.__doc__)
        or len(stub.body) > 2
        or (
            len(stub.body) == 2
            and not (
                isinstance(stub.body[1], ast.Expr)
                and isinstance(stub.body[1].value, ast.Constant)
                and stub.body[1].value.value is Ellipsis
            )
        )
    ):
        raise ValueError("expected a docstring, optional ellipsis, named parameters and a None return")
    _check_annotation_scope(stub, source, code.co_filename)
    params = {arg.arg: _annotation(arg.annotation, fn.__globals__) for arg in args.args}
    values = [ast.literal_eval(item) for item in args.defaults]
    if encode_value(tuple(values)) != encode_value(fn.__defaults__ or ()):
        raise ValueError("defaults must match the literal source")
    defaults = dict(zip(list(params)[len(params) - len(values) :], values, strict=True))
    return AgentSpec(name=fn.__name__, instructions=inspect.cleandoc(fn.__doc__), parameters=params, defaults=defaults)


def agent(fn: Callable[..., None]) -> AgentSpec:
    """Declare a provider task using a docstring-only stub in a trusted application file."""
    try:
        if type(fn) is not types.FunctionType:
            raise ValueError("expected a plain synchronous function")
        return _stub(fn)
    except (OSError, IndexError, TypeError, ValueError, SyntaxError, RecursionError) as exc:
        raise ValueError(f"cannot verify @sp.agent stub ({exc}). Use sp.AgentSpec for explicit data") from exc


def writer_spec() -> AgentSpec:
    """The built-in writer contract. Inputs are citations, never extra writer instructions."""
    from shepherd_dialect.workspace_control.prepared_task_records import WRITER_NAME

    return AgentSpec(
        name=WRITER_NAME,
        instructions="Propose the exact supplied text at the caller-selected path.",
        parameters={"repo": GitRepo, "output_path": str, "output_text": str, "inputs": dict},
        defaults={"inputs": {}},
    )
