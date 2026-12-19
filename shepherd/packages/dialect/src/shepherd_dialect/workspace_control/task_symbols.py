"""Bounded source bindings for task-contract schema v3.

The export manifest is compiler policy, not an import mechanism. Its equivalences are tested
against the public objects; changing them requires a contract-schema version change.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from shepherd_dialect.workspace_control.errors import TaskRegistrationError

if TYPE_CHECKING:
    from collections.abc import Mapping

BUILTIN_SYMBOLS = MappingProxyType(
    {
        name: f"builtins.{name}"
        for name in ("bool", "bytes", "dict", "float", "int", "list", "object", "set", "str", "tuple")
    }
)

# List each actual re-export; entire modules are never treated as interchangeable.
SEMANTIC_EXPORTS: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        "builtins": BUILTIN_SYMBOLS,
        "shepherd": MappingProxyType(
            {name: f"shepherd.{name}" for name in ("GitRepo", "May", "ReadOnly", "ReadWrite")}
        ),
        "shepherd_dialect.workspace_control": MappingProxyType(
            {name: f"shepherd.{name}" for name in ("May", "ReadOnly", "ReadWrite")}
        ),
        "shepherd_dialect.workspace_control.authority": MappingProxyType(
            {name: f"shepherd.{name}" for name in ("May", "ReadOnly", "ReadWrite", "GitRepoPath")}
        ),
        "shepherd_runtime.nucleus": MappingProxyType({"GitRepo": "shepherd.GitRepo"}),
        "shepherd_runtime.nucleus.handles": MappingProxyType({"GitRepo": "shepherd.GitRepo"}),
        "typing": MappingProxyType(
            {
                **{name: f"typing.{name}" for name in ("Annotated", "Any", "Literal", "Optional", "Union")},
                **{name.title(): f"builtins.{name}" for name in ("dict", "list", "set", "tuple")},
            }
        ),
    }
)
AUTHORING_EXPORTS = MappingProxyType({"shepherd": "task", "shepherd_runtime.nucleus": "task"})
SEMANTIC_SYMBOLS = (
    frozenset(BUILTIN_SYMBOLS.values())
    | {
        "builtins.NoneType",
        "typing.Ellipsis",
    }
    | frozenset(symbol for exports in SEMANTIC_EXPORTS.values() for symbol in exports.values())
)
_RESERVED_ROOTS = frozenset({"builtins", "shepherd", "shepherd_dialect", "shepherd_runtime", "typing"})


@dataclass(frozen=True)
class _Binding:
    kind: Literal["symbol", "module", "authoring", "function", "invalid"]
    value: str = ""
    # Without an alias, `import pkg.types` binds pkg but proves only pkg.types.
    imported_modules: frozenset[str] = frozenset()


def _member(module: str, name: str) -> _Binding:
    symbol = SEMANTIC_EXPORTS.get(module, {}).get(name)
    if symbol is not None:
        return _Binding("symbol", symbol)
    if AUTHORING_EXPORTS.get(module) == name:
        return _Binding("authoring", "shepherd.task")
    if module.split(".", 1)[0] in _RESERVED_ROOTS:
        return _Binding("invalid")
    return _Binding("symbol", f"{module}:{name}")


@dataclass
class SourceSymbols:
    """One source-ordered environment, with the roots used by the selected contract."""

    bindings: dict[str, _Binding] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)

    def binding(self, node: ast.expr) -> _Binding:
        parts: list[str] = []
        cursor = node
        while isinstance(cursor, ast.Attribute):
            parts.append(cursor.attr)
            cursor = cursor.value
        if not isinstance(cursor, ast.Name):
            return _Binding("invalid")
        self.used.add(cursor.id)
        binding = self.bindings.get(cursor.id, _Binding("invalid"))
        if not parts:
            return binding
        suffix = ".".join(reversed(parts))
        if binding.kind == "module":
            full = f"{binding.value}.{suffix}"
            for module in sorted(binding.imported_modules, key=len, reverse=True):
                if full.startswith(module + "."):
                    return _member(module, full[len(module) + 1 :])
        elif binding.kind == "symbol" and ":" in binding.value:
            return _Binding("symbol", f"{binding.value}.{suffix}")
        return _Binding("invalid")

    def resolve(self, node: ast.expr) -> str | None:
        binding = self.binding(node)
        return binding.value if binding.kind == "symbol" else None


class _BoundNames(ast.NodeVisitor):
    """Names affected by a statement at module scope; function bodies have their own scope."""

    def __init__(self) -> None:
        self.names: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            cursor = node.value
            while isinstance(cursor, ast.Attribute):
                cursor = cursor.value
            if isinstance(cursor, ast.Name):
                self.names.add(cursor.id)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            cursor = node.value
            while isinstance(cursor, (ast.Attribute, ast.Subscript)):
                cursor = cursor.value
            if isinstance(cursor, ast.Name):
                self.names.add(cursor.id)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        self.names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.names.update(alias.asname or alias.name for alias in node.names)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.names.add(node.name)
        for expression in (*node.decorator_list, *node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.names.add(node.name)
        for expression in (*node.decorator_list, *node.bases, *(keyword.value for keyword in node.keywords)):
            self.visit(expression)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name is not None:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self.names.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest is not None:
            self.names.add(node.rest)
        self.generic_visit(node)


def _apply_statement(table: SourceSymbols, node: ast.stmt, module_name: str) -> None:
    # Resolve an alias using the environment before its assignment, never a second pass.
    alias = None
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        alias = (node.targets[0].id, table.binding(node.value))
    affected = _BoundNames()
    affected.visit(node)
    if "*" in affected.names:
        raise TaskRegistrationError("star imports are not supported in task contract source")
    previous = dict(table.bindings)
    for name in affected.names:
        table.bindings[name] = _Binding("invalid")
    if isinstance(node, ast.Import):
        for item in node.names:
            local = item.asname or item.name.split(".")[0]
            value = item.name if item.asname else local
            modules = frozenset({item.name})
            prior = table.bindings.get(local)
            if prior is None or prior.kind == "invalid":
                prior = previous.get(local)
            if prior is not None and prior.kind == "module" and prior.value == value:
                modules |= prior.imported_modules
            table.bindings[local] = _Binding("module", value, modules)
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        if any(item.name == "*" for item in node.names):
            raise TaskRegistrationError("star imports are not supported in task contract source")
        for item in node.names:
            table.bindings[item.asname or item.name] = _member(node.module, item.name)
    elif isinstance(node, ast.ClassDef) and not node.decorator_list:
        table.bindings[node.name] = _Binding("symbol", f"{module_name}:{node.name}")
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        table.bindings[node.name] = _Binding("function", str(node.lineno))
    elif alias is not None:
        table.bindings[alias[0]] = alias[1]


def source_symbols(
    tree: ast.Module, module_name: str, entrypoint: ast.FunctionDef | ast.AsyncFunctionDef
) -> tuple[SourceSymbols, SourceSymbols]:
    """Return definition-time and final bindings, refusing replaced/decorated entrypoints."""
    table = SourceSymbols({name: _Binding("symbol", symbol) for name, symbol in BUILTIN_SYMBOLS.items()})
    definition = None
    for statement in tree.body:
        if statement is entrypoint:
            definition = SourceSymbols(dict(table.bindings))
            if len(entrypoint.decorator_list) > 1:
                raise TaskRegistrationError("task entrypoint supports at most one authoring decorator")
            for decorator in entrypoint.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if definition.binding(target).kind != "authoring":
                    raise TaskRegistrationError("task entrypoint has an unsupported decorator")
                if isinstance(decorator, ast.Call) and (
                    decorator.args
                    or any(keyword.arg not in {"guidance", "name", "may"} for keyword in decorator.keywords)
                ):
                    raise TaskRegistrationError("task authoring decorator requires explicit metadata keywords")
        _apply_statement(table, statement, module_name)
    assert definition is not None
    if table.bindings.get(entrypoint.name) != _Binding("function", str(entrypoint.lineno)):
        raise TaskRegistrationError("task entrypoint was rebound after its definition")
    return definition, table


def verify_final_bindings(definition: SourceSymbols, final: SourceSymbols) -> None:
    """Postponed annotation/authoring roots must not acquire another meaning after definition."""
    for name in definition.used:
        if definition.bindings.get(name) != final.bindings.get(name):
            raise TaskRegistrationError(f"task contract binding {name!r} changed after its definition")
