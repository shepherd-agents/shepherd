"""Source-order and namespace witnesses for compiler milestone F."""

from __future__ import annotations

import importlib

import pytest

from shepherd_dialect.workspace_control.authority import _allow_path_prefix_grants
from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.task_contracts import (
    CompiledTaskContract,
    compile_task_contract_from_source,
)


def _compile(source: str, *, module: str = "payloads") -> CompiledTaskContract:
    return compile_task_contract_from_source(module_name=module, qualname="work", source_text=source)


def test_private_path_gitrepo_grant_lowers_to_descriptor_before_preparation() -> None:
    source = (
        "from shepherd import May, GitRepo\n"
        "from shepherd_dialect.workspace_control.authority import GitRepoPath\n"
        'def work(repo: May[GitRepo, GitRepoPath("src/app")]) -> None:\n'
        "    pass\n"
    )
    with _allow_path_prefix_grants():
        contract = _compile(source)

    (repo_param,) = contract.parameters
    assert repo_param.to_json()["grant"]["clauses"] == [
        {"binding_ref": "workspace", "path_prefix": "src/app", "mutates": True}
    ]


@pytest.mark.parametrize(
    ("future_import", "grant_expr", "message"),
    [
        ("", "UnknownGrant", "unsupported GitRepo May grant"),
        ("from __future__ import annotations\n", "UnknownGrant", "unsupported GitRepo May grant"),
        ("", "ReadOnly, ReadWrite", "exactly one GitRepo grant"),
        ("from __future__ import annotations\n", "ReadOnly, ReadWrite", "exactly one GitRepo grant"),
    ],
)
def test_unsupported_gitrepo_may_metadata_refuses_in_compiler(
    future_import: str, grant_expr: str, message: str
) -> None:
    source = (
        f"{future_import}from shepherd import GitRepo, May, ReadOnly, ReadWrite\n"
        "UnknownGrant = object()\n"
        f"def work(repo: May[GitRepo, {grant_expr}]) -> None:\n"
        "    pass\n"
    )
    with pytest.raises(TaskRegistrationError, match=message):
        _compile(source)


def test_public_path_gitrepo_grant_refused_in_compiler() -> None:
    source = (
        "from shepherd import May, GitRepo\n"
        "from shepherd_dialect.workspace_control.authority import GitRepoPath\n"
        'def work(repo: May[GitRepo, GitRepoPath("src/app")]) -> None:\n'
        "    pass\n"
    )
    with pytest.raises(TaskRegistrationError, match=r"not part of the P-030 v0\.2 claim"):
        _compile(source)


@pytest.mark.parametrize(
    "binding",
    [
        "Repo = GitRepo\nfrom shepherd import GitRepo",
        "from shepherd import GitRepo as Repo\nRepo = factory()",
        "from shepherd import GitRepo as Repo\nRepo: object = factory()",
        "from shepherd import GitRepo as Repo\ndef Repo():\n    pass",
        "from shepherd import GitRepo as Repo\nif condition:\n    Repo = object",
        "from shepherd import GitRepo as Repo\nfor Repo in values:\n    pass",
        "from shepherd import GitRepo as Repo\nwith resource() as Repo:\n    pass",
        "from shepherd import GitRepo as Repo\ntry:\n    pass\nexcept Exception as Repo:\n    pass",
        "from shepherd import GitRepo as Repo\nmatch value:\n    case {'repo': Repo}:\n        pass",
        "from shepherd import GitRepo as Repo\ndel Repo",
        "import shepherd as sp\nsp = object\nRepo = sp.GitRepo",
        "import shepherd as sp\nsp.GitRepo = object\nRepo = sp.GitRepo",
        "import shepherd as sp\nsp.__dict__['GitRepo'] = object\nRepo = sp.GitRepo",
        "from shepherd import GitRepo as Repo\nif condition:\n    from somewhere import *",
    ],
)
def test_unproven_or_invalidated_binding_cannot_authorize(binding: str) -> None:
    with pytest.raises(TaskRegistrationError):
        _compile(f"{binding}\ndef work(repo: Repo):\n    pass\n")


@pytest.mark.parametrize(
    ("binding", "annotation"),
    [
        ("from shepherd import Missing", "Missing"),
        ("import shepherd as sp", "sp.Missing"),
        ("from typing import Missing", "Missing"),
        ("from shepherd_dialect.workspace_control import GitRepo", "GitRepo"),
        ("from shepherd_runtime.nucleus import May", "May[int, 'x']"),
    ],
)
def test_reserved_namespace_members_need_actual_manifest_exports(binding: str, annotation: str) -> None:
    with pytest.raises(TaskRegistrationError):
        _compile(f"{binding}\ndef work(value: {annotation}):\n    pass\n")


@pytest.mark.parametrize(
    "binding",
    [
        "from payloads import Payload",
        "import payloads as p\nPayload = p.Payload",
        "class Payload:\n    pass",
    ],
)
def test_nominal_types_have_one_tagged_identity(binding: str) -> None:
    contract = _compile(f"{binding}\ndef work(value: Payload):\n    pass\n")
    canonical = _compile("from payloads import Payload\ndef work(value: Payload):\n    pass\n")
    assert contract == canonical
    annotation = contract.parameters[0].annotation
    assert annotation is not None
    assert annotation.kind == "nominal"
    assert annotation.symbol == "payloads:Payload"
    assert contract.parameters[0].grant is None
    assert CompiledTaskContract.from_json(contract.to_json()) == contract


def test_dotted_import_and_nested_nominal_qualification() -> None:
    plain = _compile("from pkg.types import Outer\ndef work(value: Outer.Inner):\n    pass\n")
    qualified = _compile("import pkg.types\ndef work(value: pkg.types.Outer.Inner):\n    pass\n")
    assert plain == qualified
    assert plain.parameters[0].annotation.symbol == "pkg.types:Outer.Inner"


def test_multiple_submodule_imports_preserve_each_proven_binding() -> None:
    contract = _compile("import pkg.one, pkg.two\ndef work(a: pkg.one.A, b: pkg.two.B):\n    pass\n")
    assert [parameter.annotation.symbol for parameter in contract.parameters] == ["pkg.one:A", "pkg.two:B"]


def test_builtin_aliases_and_supported_typing_containers_normalize() -> None:
    canonical = _compile("def work(value: list[int]):\n    pass\n")
    for binding in (
        "from builtins import list as List",
        "import builtins\nList = builtins.list",
        "from typing import List",
    ):
        assert _compile(f"{binding}\ndef work(value: List[int]):\n    pass\n") == canonical


def test_unsupported_contract_and_type_epochs_refuse() -> None:
    from shepherd_dialect.workspace_control.task_contracts import CanonicalTypeNode

    payload = _compile("def work(value: int):\n    pass\n").to_json()
    payload["schema"] = "shepherd.task_contract.v2"
    with pytest.raises(ValueError, match="unsupported task-contract schema"):
        CompiledTaskContract.from_json(payload)
    with pytest.raises(ValueError, match="unsupported type-node schema"):
        CanonicalTypeNode.from_json({"schema": "shepherd.type_node.v1", "kind": "name", "symbol": "builtins.int"})


def test_source_order_can_restore_a_binding_before_definition() -> None:
    contract = _compile("Repo = factory()\nfrom shepherd import GitRepo as Repo\ndef work(repo: Repo):\n    pass\n")
    assert contract.parameters[0].grant is not None


@pytest.mark.parametrize("suffix", ["work = replacement", "del work", "if condition:\n    work = replacement"])
def test_final_entrypoint_binding_must_still_name_the_definition(suffix: str) -> None:
    with pytest.raises(TaskRegistrationError):
        _compile(f"def work():\n    pass\n{suffix}\n")


def test_annotation_binding_cannot_drift_after_definition() -> None:
    with pytest.raises(TaskRegistrationError):
        _compile("from shepherd import GitRepo\ndef work(repo: 'GitRepo'):\n    pass\nGitRepo = object\n")


def test_effect_profile_is_not_a_signature_grant() -> None:
    with pytest.raises(TaskRegistrationError):
        _compile(
            "from shepherd import GitRepo, May\nfrom shepherd_runtime.nucleus import ReadOnly\n"
            "def work(repo: May[GitRepo, ReadOnly]):\n    pass\n"
        )


@pytest.mark.parametrize("decorator", ["@sp.task", "@sp.task(guidance='Inspect')"])
def test_explicit_authoring_decorator_preserves_the_contract(decorator: str) -> None:
    definition = "def work(repo: sp.GitRepo):\n    pass\n"
    assert _compile(f"import shepherd as sp\n{decorator}\n{definition}") == _compile(
        f"import shepherd as sp\n{definition}"
    )


@pytest.mark.parametrize("decorator", ["@sp.task(other)", "@sp.task(fn=other)", "@sp.task(**options)"])
def test_authoring_decorator_cannot_substitute_another_target(decorator: str) -> None:
    with pytest.raises(TaskRegistrationError):
        _compile(f"import shepherd as sp\n{decorator}\ndef work():\n    pass\n")


def test_approved_reexports_are_real_object_equivalences() -> None:
    from shepherd_dialect.workspace_control.task_symbols import AUTHORING_EXPORTS, SEMANTIC_EXPORTS

    for module, exports in SEMANTIC_EXPORTS.items():
        if module == "typing":
            continue
        for name, canonical in exports.items():
            if canonical == "shepherd.GitRepoPath":
                canonical = "shepherd_dialect.workspace_control.authority.GitRepoPath"
            owner, _, symbol = canonical.rpartition(".")
            assert getattr(importlib.import_module(module), name) is getattr(importlib.import_module(owner), symbol)
    for module, name in AUTHORING_EXPORTS.items():
        assert getattr(importlib.import_module(module), name) is importlib.import_module("shepherd").task
