"""Trusted synthetic modules qualify elaboration only, not confinement or publication."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest


def elaborate(tmp_path, source, *, policy=None, derive_policy=False):
    (tmp_path / "declaration_fixture.py").write_text(source)
    # Every fixture is a real imported module in a fresh interpreter. This is
    # deliberately not a safety boundary for arbitrary user-supplied Python.
    code = """
import json
import sys
from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
try:
    import declaration_fixture
    contract = normalize_declaration(
        declaration_fixture.work,
        intrinsic_policy=json.loads(sys.argv[1]),
        derive_policy=json.loads(sys.argv[2]),
    )
except (ValueError, NameError, TypeError) as error:
    print(json.dumps({"error": type(error).__name__, "message": str(error)}))
else:
    print(json.dumps({"contract": contract.to_json(), "canonical": contract.canonical_bytes.decode()}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, json.dumps(policy or {}), json.dumps(derive_policy)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "declaration",
    [
        "async def work(x: int) -> int: raise AssertionError('body invoked')",
        "def work(x: int) -> int:\n    raise AssertionError('body invoked')\n    yield x",
        "async def work(x: int) -> int:\n    raise AssertionError('body invoked')\n    yield x",
        "def target(x: int) -> int: return x\ndef work(x: str) -> str: return x\nwork.__wrapped__ = target",
        "import inspect\ndef work(x: int) -> int: return x\nwork.__signature__ = inspect.Signature()",
        "def outer():\n    x = 1\n    def work(y: int) -> int: return x + y\n    return work\nwork = outer()",
        "from shepherd import task\n@task\ndef work(x: int) -> int: return x",
    ],
)
def test_unsupported_execution_shapes_refuse_without_unwrapping(tmp_path, declaration):
    result = elaborate(tmp_path, declaration)
    assert result["error"] == "UnsupportedDeclarationError"


@pytest.mark.parametrize(
    "prefix",
    [
        "from shepherd import GitRepo\ndef make_fake(): return int\nAlias = GitRepo\nAlias = make_fake()",
        "from shepherd import GitRepo\nAlias = GitRepo\nif True: Alias = int",
        "from shepherd import GitRepo\nAlias: type = int",
        "from shepherd import GitRepo\nAlias = GitRepo\nAlias = int",
    ],
)
def test_final_runtime_alias_has_no_stale_repository_grant(tmp_path, prefix):
    result = elaborate(tmp_path, prefix + "\ndef work(x: Alias) -> int: return x\n")
    assert result["contract"]["parameters"] == [
        {
            "name": "x",
            "kind": "positional_or_keyword",
            "has_default": False,
            "annotation": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"},
        }
    ]


def test_final_annotated_function_binding_supplies_contract(tmp_path):
    result = elaborate(
        tmp_path, "def work(x: str) -> str: return x\ndef replacement(x: int) -> int: return x\nwork = replacement\n"
    )
    assert result["contract"]["parameters"][0]["annotation"]["symbol"] == "builtins.int"
    assert result["contract"]["return_type"]["symbol"] == "builtins.int"


@pytest.mark.parametrize("spelling", ["list[int]", "List[int]", "Values[int]"])
def test_equivalent_runtime_aliases_have_literal_canonical_bytes(tmp_path, spelling):
    source = (
        "from typing import List, TypeVar\ntry:\n    from typing import TypeAliasType\nexcept ImportError:\n    from typing_extensions import TypeAliasType\n"
        "T = TypeVar('T')\nValues = TypeAliasType('Values', list[T], type_params=(T,))\n"
        f"def work(x: {spelling}) -> int: return len(x)\n"
    )
    result = elaborate(tmp_path, source)
    assert result["canonical"] == (
        '{"docstring":"","intrinsic_policy":{},"parameters":[{"annotation":'
        '{"args":[{"kind":"name","schema":"shepherd.type_node.v3","symbol":"builtins.int"}],'
        '"kind":"generic","schema":"shepherd.type_node.v3","symbol":"builtins.list"},'
        '"has_default":false,"kind":"positional_or_keyword","name":"x"}],'
        '"return_type":{"kind":"name","schema":"shepherd.type_node.v3","symbol":"builtins.int"},'
        '"schema":"shepherd.task_contract.v4","value_schema":"shepherd.task_value.v1"}'
    )


@pytest.mark.parametrize(
    "source",
    [
        "def work(x: GitRepo) -> int: return 0",
        "from shepherd import GitRepo\nGitRepo = make_fake()\ndef work(x: GitRepo) -> int: return 0",
        "@unknown_decorator\ndef work(x: int) -> int: return x",
        "from __future__ import annotations\nfrom typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING: from shepherd import GitRepo\ndef work(x: GitRepo) -> int: return 0",
        "def GitRepo(): pass\ndef work(x: GitRepo) -> int: return 0",
        "from shepherd import GitRepo\nGitRepo: type = make_fake()\ndef work(x: GitRepo) -> int: return 0",
    ],
)
def test_runtime_counterexamples_do_not_synthesize_authority(tmp_path, source):
    assert elaborate(tmp_path, source)["error"] in {"NameError", "UnsupportedDeclarationError"}


def test_postponed_annotation_uses_final_runtime_binding(tmp_path):
    result = elaborate(
        tmp_path,
        "from __future__ import annotations\nfrom shepherd import GitRepo\n"
        "def work(x: GitRepo) -> int: return 0\nGitRepo = int\n",
    )
    parameter = result["contract"]["parameters"][0]
    assert parameter["annotation"]["symbol"] == "builtins.int"
    assert "grant" not in parameter


def test_real_readonly_metadata_survives_import_restoration(tmp_path):
    source = (
        "from shepherd import GitRepo, May, ReadOnly\n"
        "def factory(): return int\nGitRepo = factory()\n"
        "if True: from shepherd import GitRepo\n"
        "def work(repo: May[GitRepo, ReadOnly]) -> int: return 0\n"
    )
    parameter = elaborate(tmp_path, source, policy={"may_default": "ReadOnly"})["contract"]["parameters"][0]
    assert parameter["annotation"]["metadata"] == [{"kind": "gitrepo_grant", "profile": "readonly"}]
    assert parameter["grant"]["clauses"][0]["mutates"] is False


@pytest.mark.parametrize(
    ("parameters", "expected_policy", "expected_provenance", "expected_mutations"),
    [
        ("repo: May[GitRepo, ReadOnly]", "ReadOnly", "derived", [False]),
        ("repo: May[GitRepo, ReadWrite]", "ReadWrite", "derived", [True]),
        (
            "reader: May[GitRepo, ReadOnly], writer: May[GitRepo, ReadWrite]",
            "ReadWrite",
            "derived",
            [False, True],
        ),
        ("repo: GitRepo", "ReadWrite", "derived", [True]),
        ("value: int", "ReadWrite", "default", []),
    ],
)
def test_derived_ceiling_is_the_join_of_normalized_grants(
    tmp_path, parameters, expected_policy, expected_provenance, expected_mutations
):
    result = elaborate(
        tmp_path,
        f"from shepherd import GitRepo, May, ReadOnly, ReadWrite\ndef work({parameters}) -> int: return 1\n",
        derive_policy=True,
    )
    contract = result["contract"]
    grants = [parameter["grant"] for parameter in contract["parameters"] if "grant" in parameter]
    mutations = [grant["clauses"][0]["mutates"] for grant in grants]
    assert contract["intrinsic_policy"] == {"may_default": expected_policy}
    assert mutations == expected_mutations
    # Provenance is a host publication fact, but this independently recomputed
    # label documents which branch the normalized declaration selects.
    from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract, derive_prepared_ceiling

    _, provenance = derive_prepared_ceiling(PreparedTaskContract.from_json(contract))
    assert provenance == expected_provenance


def test_runtime_mutable_default_is_frozen_and_fresh_per_binding(tmp_path):
    from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract

    result = elaborate(tmp_path, "def work(options: dict[str, list[int]] = {'z': [3], 'a': [1]}) -> int: return 0\n")
    contract = PreparedTaskContract(result["canonical"].encode())
    first = contract.bind_values().arguments["options"]
    assert list(first) == ["z", "a"]
    first["z"].append(4)
    assert contract.bind_values().arguments["options"] == {"z": [3], "a": [1]}
