"""Lane C, LC-3a: per-binding grant capture.

The v0.1 compiler accepted ``May[GitRepo, ...]`` only on the injected ``repo`` parameter. LC-3a
lifts that gate so a grant is captured on *any* parameter (the param name rides ``grant_ref``),
which is what the multi-binding path (fenced until LC-4) reads. Single-binding capture is unchanged.
"""

from __future__ import annotations

import ast

from shepherd_runtime.nucleus import GitRepo

from shepherd_dialect.workspace_control import May, ReadOnly, ReadWrite
from shepherd_dialect.workspace_control.authority_declarations import (
    compile_gitrepo_grant_from_annotation,
    compile_gitrepo_grant_from_ast_annotation,
)


def test_non_repo_param_captures_readonly_grant() -> None:
    descriptor = compile_gitrepo_grant_from_annotation(May[GitRepo, ReadOnly], parameter_name="docs")
    assert descriptor is not None  # would have raised on v0.1 (non-repo gate)
    assert descriptor.grant_ref == "signature:docs"
    assert len(descriptor.clauses) == 1
    assert descriptor.clauses[0].mutates is False  # ReadOnly


def test_non_repo_param_captures_readwrite_grant() -> None:
    descriptor = compile_gitrepo_grant_from_annotation(May[GitRepo, ReadWrite], parameter_name="backend")
    assert descriptor is not None
    assert descriptor.grant_ref == "signature:backend"
    assert descriptor.clauses[0].mutates is None  # ReadWrite = unconstrained mutates


def test_repo_param_capture_unchanged() -> None:
    descriptor = compile_gitrepo_grant_from_annotation(May[GitRepo, ReadOnly], parameter_name="repo")
    assert descriptor is not None
    assert descriptor.grant_ref == "signature:repo"


def test_bare_gitrepo_annotation_defaults_to_readwrite_grant() -> None:
    descriptor = compile_gitrepo_grant_from_annotation(GitRepo, parameter_name="docs")
    assert descriptor is not None
    assert descriptor.grant_ref == "signature:docs"
    assert descriptor.clauses[0].mutates is None


def test_non_gitrepo_annotation_is_not_a_grant() -> None:
    assert compile_gitrepo_grant_from_annotation(str, parameter_name="issue") is None


def test_ast_bare_gitrepo_annotations_default_to_readwrite_grant() -> None:
    tree = ast.parse("def fix(repo: GitRepo, backend: sp.GitRepo):\n    return None\n")
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    repo = compile_gitrepo_grant_from_ast_annotation(fn.args.args[0].annotation, parameter_name="repo")
    backend = compile_gitrepo_grant_from_ast_annotation(fn.args.args[1].annotation, parameter_name="backend")
    assert repo is not None
    assert backend is not None
    assert repo.grant_ref == "signature:repo"
    assert backend.grant_ref == "signature:backend"
    assert repo.clauses[0].mutates is None
    assert backend.clauses[0].mutates is None


# --- LC-3b: per-param reader + fail-closed join --------------------------------------------

import pytest

from shepherd_dialect.workspace_control.authority import (
    gitrepo_grant_descriptor_from_public_grant,
)
from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.task_contracts import compile_task_contract_from_source
from shepherd_dialect.workspace_control.task_sources import (
    _join_bindings_to_grants,
    _workspace_gitrepo_grants_by_param_contract,
)


def _grant(param: str, grant: object):
    return gitrepo_grant_descriptor_from_public_grant(grant, grant_ref=f"signature:{param}")


def test_grants_by_param_reads_every_granted_parameter() -> None:
    contract = compile_task_contract_from_source(
        module_name="tests.lane_c",
        qualname="task",
        source_text=(
            "import shepherd as sp\n\n"
            "def task(docs: sp.May[sp.GitRepo, sp.ReadOnly], "
            "backend: sp.May[sp.GitRepo, sp.ReadWrite], issue: str):\n    pass\n"
        ),
    )
    by_param = _workspace_gitrepo_grants_by_param_contract(contract)
    assert set(by_param) == {"docs", "backend"}


def test_join_exact_correspondence_returns_sorted_triples() -> None:
    grants = {"docs": _grant("docs", ReadOnly), "backend": _grant("backend", ReadWrite)}
    roots = {"docs": "/ws/docs", "backend": "/ws/backend"}
    joined = _join_bindings_to_grants(binding_roots=roots, grants_by_param=grants)
    assert [name for name, _root, _grant in joined] == ["backend", "docs"]
    assert [root for _name, root, _grant in joined] == ["/ws/backend", "/ws/docs"]


def test_join_granted_param_without_binding_fails_closed() -> None:
    grants = {"docs": _grant("docs", ReadOnly), "backend": _grant("backend", ReadWrite)}
    roots = {"backend": "/ws/backend"}  # docs is granted but never bound → would run ungranted
    with pytest.raises(WorkspaceControlError, match="no matching binding"):
        _join_bindings_to_grants(binding_roots=roots, grants_by_param=grants)


def test_join_binding_without_grant_fails_closed() -> None:
    grants = {"backend": _grant("backend", ReadWrite)}
    roots = {"docs": "/ws/docs", "backend": "/ws/backend"}  # docs bound but ungranted → silent authority
    with pytest.raises(WorkspaceControlError, match="no matching May"):
        _join_bindings_to_grants(binding_roots=roots, grants_by_param=grants)
