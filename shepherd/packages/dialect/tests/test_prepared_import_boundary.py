"""First pure-owner slice; artifact/lock extraction and full D remain outstanding."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

PURE = (
    "_prepared_json",
    "task_wire",
    "task_values",
    "prepared_types",
    "prepared_contracts",
    "identity_json",
)
SOURCE = Path(__file__).resolve().parents[1] / "src/shepherd_dialect/workspace_control"


def _runtime_nodes(node):
    # These owners use the literal imported TYPE_CHECKING guard. Other guards
    # remain runtime edges, including function-local and conditional imports.
    if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
        for child in node.orelse:
            yield from _runtime_nodes(child)
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _runtime_nodes(child)


def _violations(source):
    failures = []
    allowed = {f"shepherd_dialect.workspace_control.{name}" for name in PURE}
    for node in _runtime_nodes(ast.parse(source)):
        imports = []
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports = [node.module or ""] if not node.level else ["relative-import"]
        for name in imports:
            if name not in allowed and name.split(".")[0] not in sys.stdlib_module_names:
                failures.append(name)
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name in {"__import__", "import_module", "exec", "eval", "get_type_hints"}:
                failures.append(name)
    return failures


@pytest.mark.parametrize("owner", PURE)
def test_pure_value_owner_imports_are_bounded(owner):
    assert _violations((SOURCE / f"{owner}.py").read_text()) == []


@pytest.mark.parametrize(
    "source",
    [
        "import vcs_core",  # Also catches an eager initializer if included as a root.
        "def verify():\n    from vcs_core.runtime_api import StoredFileImage",
        "import importlib\ndef decode(name):\n    return importlib.import_module(name)",
        "from typing import get_type_hints\ndef decode(cls):\n    return get_type_hints(cls)",
    ],
)
def test_pure_owner_guard_detects_hidden_runtime_edges(source):
    assert _violations(source)


def test_normal_import_and_contract_operations_do_not_load_execution(tmp_path):
    # Fresh process and installed/editable package resolution: no sys.path edits,
    # synthetic package initializer, pre-imported pytest modules or source loader.
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import importlib
import sys
from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract
from shepherd_dialect.workspace_control.task_values import TaskValue
for name in ("_prepared_json", "task_wire", "task_values", "prepared_types", "prepared_contracts", "identity_json"):
    importlib.import_module("shepherd_dialect.workspace_control." + name)
type_node = {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"}
contract = PreparedTaskContract.from_json({
    "schema": "shepherd.task_contract.v4", "value_schema": "shepherd.task_value.v1",
    "parameters": [{"name": "x", "kind": "positional_or_keyword", "annotation": type_node,
                    "has_default": True, "default": {"type": "int", "value": 7}}],
    "return_type": type_node, "docstring": "", "intrinsic_policy": {},
})
restored = PreparedTaskContract(contract.canonical_bytes)
assert restored.digest == contract.digest
assert restored.bind_values().arguments == {"x": 7}
assert restored.validate_result(TaskValue.from_value(8)) == 8
for name in sys.modules:
    assert not name.startswith(("vcs_core", "shepherd_runtime")), name
    assert name not in {"shepherd_dialect.workspace_control.workspace", "shepherd_dialect.workspace_control.registration"}, name
""",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_lazy_facade_retains_exact_canonical_exports(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import importlib
import shepherd_dialect.workspace_control as facade
assert set(facade.__all__) == set(facade._EXPORTS)
for name, (module, attribute) in facade._EXPORTS.items():
    assert getattr(facade, name) is getattr(importlib.import_module(module), attribute), name
    assert name in dir(facade)
try:
    facade.no_such_export
except AttributeError:
    pass
else:
    raise AssertionError("unknown export accepted")
""",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_grant_owner_cannot_hide_core_imports_in_helpers():
    """The declaration owner cannot defer execution imports into noun operations."""
    nodes = tuple(_runtime_nodes(ast.parse((SOURCE / "authority.py").read_text())))
    for node in nodes:
        if isinstance(node, ast.Import):
            assert all(not name.name.startswith("vcs_core") for name in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("vcs_core")
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            assert name not in {"__import__", "import_module", "exec", "eval"}


@pytest.mark.parametrize("first", ["shepherd", "shepherd_dialect.workspace_control.authority"])
def test_public_grants_and_elaboration_do_not_import_execution(tmp_path, first):
    """Use real imports and canonical grant objects while the engine is unavailable."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", DECLARATION_IMPORT_PROBE, first],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# Also run verbatim with a wheel-installed interpreter outside the checkout.
DECLARATION_IMPORT_PROBE = """
import importlib
import importlib.abc
import sys
class NoEngine(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'vcs_core', 'pygit2'}:
            raise AssertionError('declaration imported execution: ' + fullname)
sys.meta_path.insert(0, NoEngine())
importlib.import_module(sys.argv[1])
import shepherd as sp
from shepherd_dialect import workspace_control as facade
from shepherd_dialect.workspace_control import authority as grants
from shepherd_runtime.nucleus import GitRepo
from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
assert sp.GitRepo is GitRepo
for name in ('May', 'ReadOnly', 'ReadWrite', 'GitRepoGrant'):
    assert getattr(sp, name) is getattr(facade, name) is getattr(grants, name)
descriptor = sp.ReadOnly.to_descriptor(grant_ref='signature:repo').to_descriptor()
assert descriptor == {
    'schema': 'shepherd.workspace-control.gitrepo-grant.v1',
    'grant_ref': 'signature:repo', 'clauses': [{'binding_ref': 'workspace', 'mutates': False}],
}
namespace = {'__name__': '__main__'}
exec('from shepherd import GitRepo, May, ReadOnly\\ndef work(repo: May[GitRepo, ReadOnly]) -> int: return 1', namespace)
contract = normalize_declaration(namespace['work'], intrinsic_policy={'may_default': 'ReadOnly'})
assert contract.to_json()['parameters'][0]['grant'] == descriptor
assert contract == type(contract)(contract.canonical_bytes)
assert not any(n.split('.')[0] in {'vcs_core', 'pygit2'} for n in sys.modules)
"""
