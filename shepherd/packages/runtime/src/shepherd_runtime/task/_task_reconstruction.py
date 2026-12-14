"""Runtime-private task reconstruction primitives."""

from __future__ import annotations

import ast
import uuid
from typing import TYPE_CHECKING, Any

from shepherd_runtime.task.reconstruction import ReconstructionError, reconstruct_task_class
from shepherd_runtime.task.source_validation import SourceValidationError, validate_task_source

from ._source_state import reconstruction_source

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from types import ModuleType

try:
    from pydantic import ValidationError as PydanticValidationError
except ImportError:
    PydanticValidationError = None  # type: ignore[misc,assignment]

__all__ = [
    "SECURE_ALLOWED_DUNDERS",
    "SECURE_ALLOWED_MODULES",
    "SECURE_FORBIDDEN_NAMES",
    "SHEPHERD_IMPORTS",
    "STANDARD_IMPORTS",
    "ReconstructionError",
    "reconstruct_task_class",
    "secure_reconstruct_task_class",
]


STANDARD_IMPORTS = [
    "from __future__ import annotations",
    "from pydantic import BaseModel, Field",
    "from typing import Any, Literal, Optional, Union, Annotated",
]

SHEPHERD_IMPORTS = [
    "from shepherd_runtime.task.authoring import Artifact, Context, Input, Output, task",
]

SECURE_FORBIDDEN_NAMES = frozenset(
    {
        "__import__",
        "__builtins__",
        "__loader__",
        "__spec__",
        "eval",
        "exec",
        "compile",
        "open",
        "input",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "hasattr",
        "type",
        "object",
        "super",
        "delattr",
        "dir",
    }
)

SECURE_ALLOWED_DUNDERS = frozenset(
    {
        "__init__",
        "__str__",
        "__repr__",
        "__eq__",
        "__hash__",
        "__name__",
        "__doc__",
        "__module__",
        "__qualname__",
        "__class__",
        "__dict__",
        "__annotations__",
    }
)

SECURE_ALLOWED_MODULES = frozenset(
    {
        "pydantic",
        "typing",
        "typing_extensions",
        "shepherd_core",
        "shepherd_runtime",
        "dataclasses",
        "enum",
        "abc",
        "functools",
        "collections",
        "re",
    }
)


def _check_restricted_python_available() -> bool:
    """Check if RestrictedPython is available."""
    import importlib.util

    return importlib.util.find_spec("RestrictedPython") is not None


def secure_reconstruct_task_class(
    source: str,
    imports: list[str] | None = None,
    extra_namespace: dict[str, Any] | None = None,
    *,
    allowed_imports: frozenset[str] = frozenset(),
) -> type:
    """Load a trusted local task with advisory checks. Never submit untrusted code here."""
    if not _check_restricted_python_available():
        raise ImportError(
            "RestrictedPython is required for secure reconstruction. Install with: pip install RestrictedPython"
        )

    from RestrictedPython import RestrictingNodeTransformer, compile_restricted_exec  # type: ignore[import-untyped]
    from RestrictedPython.Eval import default_guarded_getitem, default_guarded_getiter  # type: ignore[import-untyped]
    from RestrictedPython.Guards import guarded_iter_unpack_sequence, safer_getattr  # type: ignore[import-untyped]
    from RestrictedPython.transformer import INSPECT_ATTRIBUTES, copy_locations  # type: ignore[import-untyped]

    violations = validate_task_source(source)
    if violations:
        raise SourceValidationError(violations)
    # Local reconstruction has no confinement boundary. Reject executable module
    # and class statements outside the declarative task vocabulary before compilation.
    for statement in ast.parse(source).body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        if not isinstance(statement, ast.ClassDef):
            raise SourceValidationError(["Expected a local task class declaration"])
        if any(not isinstance(item, ast.Name) or item.id != "task" for item in statement.decorator_list):
            raise SourceValidationError(["Only the task decorator is supported"])
        for member in statement.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef, ast.AnnAssign, ast.Pass)):
                continue
            if isinstance(member, ast.Expr) and isinstance(member.value, ast.Constant):
                continue
            raise SourceValidationError(["Expected a task field or method declaration"])

    class PydanticSafeNodeTransformer(RestrictingNodeTransformer):  # type: ignore[misc]
        """Extended transformer that supports Pydantic's annotated assignments."""

        def check_name(  # type: ignore[no-untyped-def]  # noqa: ANN202
            self, node: ast.AST, name: str | None, allow_magic_methods: bool = False
        ):
            if name is None:
                return
            if name in SECURE_FORBIDDEN_NAMES:
                self.error(node, f'"{name}" is a reserved/forbidden name.')
                return
            if name.endswith("__roles__"):
                self.error(node, f'"{name}" is invalid (ends with __roles__).')
                return
            if name.startswith("__") and name.endswith("__") and name not in SECURE_ALLOWED_DUNDERS:
                self.error(node, f'"{name}" is not in the allowed dunder methods.')

        def visit_Attribute(self, node: ast.Attribute):  # type: ignore[no-untyped-def]  # noqa: ANN202
            if node.attr.endswith("__roles__"):
                self.error(node, f'"{node.attr}" is invalid (ends with __roles__).')

            if node.attr in INSPECT_ATTRIBUTES:
                self.error(node, f'"{node.attr}" is a restricted inspection attribute.')

            if node.attr.startswith("__") and node.attr.endswith("__") and node.attr not in SECURE_ALLOWED_DUNDERS:
                self.error(node, f'"{node.attr}" is not in the allowed dunder attributes.')

            if isinstance(node.ctx, ast.Load):
                node = self.node_contents_visit(node)
                new_node = ast.Call(
                    func=ast.Name("_getattr_", ast.Load()),
                    args=[node.value, ast.Constant(node.attr)],
                    keywords=[],
                )
                copy_locations(new_node, node)
                return new_node

            if isinstance(node.ctx, (ast.Store, ast.Del)):
                node = self.node_contents_visit(node)
                new_value = ast.Call(func=ast.Name("_write_", ast.Load()), args=[node.value], keywords=[])
                copy_locations(new_value, node.value)
                node.value = new_value
                return node

            raise NotImplementedError(f"Unknown ctx type: {type(node.ctx)}")

        def visit_AnnAssign(self, node: ast.AnnAssign):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_TypeAlias(self, node: ast.AST):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_TypeVar(self, node: ast.AST):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_TypeVarTuple(self, node: ast.AST):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_ParamSpec(self, node: ast.AST):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_AsyncFor(self, node: ast.AsyncFor):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_AsyncWith(self, node: ast.AsyncWith):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

        def visit_Await(self, node: ast.Await):  # type: ignore[no-untyped-def]  # noqa: ANN202
            return self.node_contents_visit(node)

    byte_code = compile_restricted_exec(
        source,
        filename="<restricted_task>",
        policy=PydanticSafeNodeTransformer,
    )
    if byte_code.errors:
        raise SourceValidationError(list(byte_code.errors))

    from pydantic import BaseModel, Field

    from shepherd_runtime.task.authoring import Artifact, Context, Input, Output, task

    safe_builtins: dict[str, object] = {
        "True": True,
        "False": False,
        "None": None,
        "__build_class__": __build_class__,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
        "list": list,
        "dict": dict,
        "set": set,
        "tuple": tuple,
        "len": len,
        "range": range,
        "enumerate": enumerate,
        "zip": zip,
        "map": map,
        "filter": filter,
        "sorted": sorted,
        "min": min,
        "max": max,
        "sum": sum,
        "all": all,
        "any": any,
        "repr": repr,
        "hash": hash,
        "callable": callable,
        "property": property,
        "staticmethod": staticmethod,
        "classmethod": classmethod,
        "Exception": Exception,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "KeyError": KeyError,
        "AttributeError": AttributeError,
        "RuntimeError": RuntimeError,
    }

    effective_allowed_modules = SECURE_ALLOWED_MODULES | allowed_imports

    def restricted_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: Mapping[str, Any] | None = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> ModuleType:
        root_module = name.split(".", 1)[0]
        if root_module in effective_allowed_modules or name in effective_allowed_modules:
            return __import__(name, globals, locals, fromlist, level)
        raise ImportError(f"Import of '{name}' is not allowed in restricted mode")

    safe_builtins["__import__"] = restricted_import

    module_name = f"shepherd_restricted_{uuid.uuid4().hex[:8]}"
    _globals = {
        "__builtins__": safe_builtins,
        "__name__": module_name,
        "__doc__": None,
        "__metaclass__": type,
        "_getattr_": safer_getattr,
        "_getitem_": default_guarded_getitem,
        "_getiter_": default_guarded_getiter,
        "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
        "_write_": lambda x: x,
        "BaseModel": BaseModel,
        "Field": Field,
        "task": task,
        "Input": Input,
        "Output": Output,
        "Context": Context,
        "Artifact": Artifact,
        "Any": Any,
        "Literal": __import__("typing").Literal,
        "Optional": __import__("typing").Optional,
        "Union": __import__("typing").Union,
        "Annotated": __import__("typing").Annotated,
    }

    if extra_namespace:
        if any(key.startswith("_") or key in SECURE_FORBIDDEN_NAMES or key in safe_builtins for key in extra_namespace):
            raise SourceValidationError(["Reserved reconstruction namespace name"])
        _globals.update(extra_namespace)

    token = reconstruction_source.set(source)
    try:
        exec(byte_code.code, _globals)  # noqa: S102
    finally:
        reconstruction_source.reset(token)

    for obj in _globals.values():
        if isinstance(obj, type) and hasattr(obj, "_task_meta"):
            return obj

    raise ReconstructionError(
        error_type="MISSING_TASK_DECORATOR",
        message="No @task class found in restricted source",
        suggestion="Ensure the source includes a class decorated with @task.",
    )
