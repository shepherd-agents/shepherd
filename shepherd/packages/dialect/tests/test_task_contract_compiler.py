from __future__ import annotations

import json
from pathlib import Path

import pytest

from shepherd_dialect.workspace_control.authority import ReadOnly
from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.task_contracts import (
    CompiledTaskContract,
    compile_task_contract_from_source,
)


def _compile(source: str, *, entrypoint: str = "work") -> CompiledTaskContract:
    return compile_task_contract_from_source(module_name="example.tasks", qualname=entrypoint, source_text=source)


def test_bare_qualified_and_aliased_public_symbols_compile_identically() -> None:
    sources = (
        "from shepherd import GitRepo\ndef work(repo: GitRepo) -> GitRepo:\n 'Do work.'\n",
        "import shepherd as sp\ndef work(repo: sp.GitRepo) -> sp.GitRepo:\n 'Do work.'\n",
        "from shepherd import GitRepo as Repo\ndef work(repo: Repo) -> Repo:\n 'Do work.'\n",
        "from shepherd import GitRepo\nRepo = GitRepo\ndef work(repo: Repo) -> Repo:\n 'Do work.'\n",
    )
    contracts = [_compile(source) for source in sources]
    semantic = [
        {
            "parameters": [parameter.to_json() for parameter in contract.parameters],
            "return_type": contract.return_type.to_json() if contract.return_type else None,
            "docstring": contract.docstring,
        }
        for contract in contracts
    ]
    assert semantic == [semantic[0]] * len(semantic)
    assert contracts[0].parameters[0].grant == contracts[-1].parameters[0].grant


def test_may_alias_and_postponed_annotation_preserve_grant() -> None:
    source = '''
from __future__ import annotations
from shepherd import GitRepo as Repo, May as Allowed, ReadOnly as RO

def work(repo: "Allowed[Repo, RO]", note: str = "ok") -> list[Repo | None]:
    """Inspect without writing."""
'''
    contract = _compile(source)
    repo = contract.parameters[0]
    assert repo.grant is not None
    assert repo.to_json()["grant"] == ReadOnly.to_descriptor(grant_ref="signature:repo").to_descriptor()
    assert repo.grant["clauses"][0]["mutates"] is False  # type: ignore[index]
    assert contract.parameters[1].default == "ok"
    assert contract.return_type is not None
    assert contract.return_type.kind == "generic"


def test_contract_identity_includes_docstring_but_not_source_spelling() -> None:
    bare = _compile("from shepherd import GitRepo\ndef work(repo: GitRepo):\n 'First prompt.'\n")
    qualified = _compile("import shepherd as sp\ndef work(repo: sp.GitRepo):\n 'First prompt.'\n")
    changed_prompt = _compile("from shepherd import GitRepo\ndef work(repo: GitRepo):\n 'Second prompt.'\n")
    assert bare.digest == qualified.digest
    assert bare.digest != changed_prompt.digest


def test_canonical_round_trip_and_unknown_version_refusal() -> None:
    contract = _compile(
        "from typing import Optional\n"
        "def work(value: Optional[int], /, *, labels: tuple[str, ...] = ('a',)) -> dict[str, int]:\n"
        " 'Normalize.'\n"
    )
    restored = CompiledTaskContract.from_json(json.loads(contract.canonical_bytes))
    assert restored == contract
    payload = restored.to_json()
    payload["schema"] = "shepherd.task_contract.v999"
    with pytest.raises(ValueError, match="unsupported task-contract schema"):
        CompiledTaskContract.from_json(payload)


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("def work(value: Missing):\n pass\n", "unsupported or unresolved"),
        (
            "from shepherd import May, GitRepo\ndef work(repo: May[GitRepo, Missing]):\n pass\n",
            "unsupported GitRepo May grant",
        ),
        ("def work(value: int = factory()):\n pass\n", "bounded literal"),
        ("class work:\n pass\n", "class task entrypoints"),
    ],
)
def test_unsafe_or_unresolved_contracts_refuse(source: str, message: str) -> None:
    with pytest.raises(TaskRegistrationError, match=message):
        _compile(source)


def test_unresolved_authority_alias_never_degrades_to_plain_parameter() -> None:
    source = "from shepherd import May, GitRepo\ndef work(repo: Alias[GitRepo, ReadOnly]):\n pass\n"
    with pytest.raises(TaskRegistrationError, match="unresolved generic"):
        _compile(source)


def test_compiler_source_has_no_runtime_or_substrate_engine_dependency() -> None:
    import shepherd_dialect.workspace_control.task_contracts as compiler

    source = Path(compiler.__file__).read_text(encoding="utf-8")
    forbidden = ("vcs_core", "confinement", "placement", "launch_lowering", "podman")
    assert all(token not in source.lower() for token in forbidden)
