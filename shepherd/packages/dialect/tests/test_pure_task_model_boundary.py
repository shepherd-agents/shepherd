"""Milestone-D structural and runtime boundary for the prepared task model."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import shepherd_dialect.workspace_control.pure_task_model as model

PACKAGE = Path(model.__file__).parent
INITIALIZERS = (PACKAGE.parent / "__init__.py", PACKAGE / "__init__.py")
ROOT = "shepherd_dialect.workspace_control.pure_task_model"
EXPECTED_EXPORTS = {
    "PreparedTaskArtifact",
    "PreparedTaskAttestation",
    "PreparedTaskContract",
    "PreparedTaskLock",
    "PreparedTaskVersion",
    "PreparedType",
    "ResolvedTaskGraphRecord",
    "ResolvedTaskNode",
    "TaskDependencySpec",
    "TaskRevisionSpec",
    "TaskValue",
    "admit_prepared_declaration",
    "declaration_inputs",
    "decode_call",
    "encode_call",
    "matches_type",
    "prepared_task_lock",
    "procedure_digest",
    "validate_artifact_envelope",
    "validate_artifact_ref",
    "validate_contract",
    "validate_ledger",
    "validate_lock",
    "validate_type",
}
FORBIDDEN_PREFIXES = (
    "vcs_core",
    "shepherd_dialect.confinement",
    "shepherd_dialect.providers",
    "shepherd_dialect.run_driver",
    "shepherd_dialect.workspace_control._confined",
    "shepherd_dialect.workspace_control.drivers",
    "shepherd_dialect.workspace_control.preparation",
    "shepherd_dialect.workspace_control.prepared_retention",
    "shepherd_dialect.workspace_control.registration",
    "shepherd_dialect.workspace_control.workspace",
)


def _module_file(module: str) -> Path | None:
    prefix = "shepherd_dialect.workspace_control."
    if not module.startswith(prefix):
        return None
    path = PACKAGE / (module.removeprefix(prefix).replace(".", "/") + ".py")
    return path if path.is_file() else None


def _imports(source: str, module: str) -> set[str]:
    """Return every static import and refuse unclassified dynamic imports."""
    tree = ast.parse(source)
    result: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                raise AssertionError(f"relative import is unclassified in {module}:{node.lineno}")
            if node.module is not None:
                result.add(node.module)
        elif isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name) and target.id == "__import__":
                raise AssertionError(f"dynamic import is unclassified in {module}:{node.lineno}")
            if isinstance(target, ast.Attribute) and target.attr == "import_module":
                raise AssertionError(f"dynamic import is unclassified in {module}:{node.lineno}")
    return result


def _closure(root: str) -> set[str]:
    pending = [root]
    seen: set[str] = set()
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        path = _module_file(module)
        assert path is not None, module
        imports = _imports(path.read_text(encoding="utf-8"), module)
        forbidden = sorted(name for name in imports if name.startswith(FORBIDDEN_PREFIXES))
        assert not forbidden, f"{module} reaches effectful modules: {forbidden}"
        pending.extend(name for name in imports if _module_file(name) is not None)
    return seen


def _top_level_imports(path: Path) -> set[str]:
    """Inspect imports executed while Python initializes a parent package."""
    result: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            result.add(node.module)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            raise AssertionError(f"unclassified top-level call in {path}:{node.lineno}")
    return result


def test_pure_task_model_has_exact_exports_and_transitive_engine_free_closure() -> None:
    assert set(model.__all__) == EXPECTED_EXPORTS
    assert {name for name in dir(model) if not name.startswith("_")} == EXPECTED_EXPORTS
    closure = _closure(ROOT)
    assert {
        "shepherd_dialect.workspace_control.prepared_contracts",
        "shepherd_dialect.workspace_control.prepared_task_records",
        "shepherd_dialect.workspace_control.prepared_types",
        "shepherd_dialect.workspace_control.task_records",
        "shepherd_dialect.workspace_control.task_values",
    } <= closure
    for initializer in INITIALIZERS:
        imports = _top_level_imports(initializer)
        assert not [name for name in imports if name.startswith(FORBIDDEN_PREFIXES)]


def test_import_scanner_sees_method_local_and_refuses_dynamic_imports() -> None:
    assert _imports("def f():\n import vcs_core\n", "fixture") == {"vcs_core"}
    with pytest.raises(AssertionError, match="dynamic import"):
        _imports("def f(name):\n return __import__(name)\n", "fixture")
    with pytest.raises(AssertionError, match="dynamic import"):
        _imports("def f(importlib, name):\n return importlib.import_module(name)\n", "fixture")


def test_fresh_process_import_does_not_initialize_engine_modules() -> None:
    script = f"""import importlib.abc,sys
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname == 'vcs_core' or fullname.startswith('vcs_core.'):
   raise RuntimeError('engine import: ' + fullname)
sys.meta_path.insert(0, Block())
import shepherd_dialect.workspace_control.pure_task_model as model
assert set(model.__all__) == {EXPECTED_EXPORTS!r}
assert not any(name == 'vcs_core' or name.startswith('vcs_core.') for name in sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=20)
