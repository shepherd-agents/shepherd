"""GitRepo grant syntax is represented by the canonical type tree, not a side channel."""

from __future__ import annotations

import ast

import shepherd as sp

from shepherd_dialect.workspace_control.authority_declarations import (
    gitrepo_grant_spelling,
    gitrepo_grant_spelling_from_ast,
)
from shepherd_dialect.workspace_control.task_contracts import compile_task_contract_from_source


def _contract(annotation: str):
    return compile_task_contract_from_source(
        module_name="tests.grant_spelling",
        qualname="task",
        source_text=f"import shepherd as sp\n\ndef task(repo: {annotation}, topic: str) -> None:\n    pass\n",
    )


def test_runtime_spelling_classifier_remains_available_to_lints() -> None:
    assert gitrepo_grant_spelling(sp.GitRepo) == "bare"
    assert gitrepo_grant_spelling(sp.May[sp.GitRepo, sp.ReadWrite]) == "may"
    assert gitrepo_grant_spelling(sp.May[sp.GitRepo, sp.ReadOnly]) == "may"


def test_ast_spelling_classifier_remains_available_to_lints() -> None:
    assert gitrepo_grant_spelling_from_ast(ast.parse("GitRepo", mode="eval").body) == "bare"
    assert gitrepo_grant_spelling_from_ast(ast.parse("sp.GitRepo", mode="eval").body) == "bare"
    assert gitrepo_grant_spelling_from_ast(ast.parse("May[GitRepo, ReadWrite]", mode="eval").body) == "may"


def test_bare_and_explicit_readwrite_share_authority_but_not_type_syntax() -> None:
    bare = _contract("sp.GitRepo")
    explicit = _contract("sp.May[sp.GitRepo, sp.ReadWrite]")

    bare_repo = bare.parameters[0]
    explicit_repo = explicit.parameters[0]
    assert bare_repo.grant == explicit_repo.grant
    assert bare_repo.annotation != explicit_repo.annotation

    # The typed annotation is the syntax-preserving evidence. The durable contract has no
    # parallel `gitrepo_grant_spelling` field that can drift from it.
    assert "gitrepo_grant_spelling" not in bare_repo.to_json()
    assert "gitrepo_grant_spelling" not in explicit_repo.to_json()


def test_plain_value_parameter_carries_no_grant() -> None:
    contract = _contract("sp.GitRepo")
    assert contract.parameters[1].name == "topic"
    assert contract.parameters[1].grant is None
