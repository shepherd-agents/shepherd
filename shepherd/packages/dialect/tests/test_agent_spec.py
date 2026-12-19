"""Authoring, canonical wire, and coupled permission regressions."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace

import pytest
import shepherd as sp

from shepherd_dialect.workspace_control._grant_values import grant_profile


def _data():
    return sp.AgentSpec(
        name="revise",
        instructions="Read the docs.\nEdit backend.",
        parameters={"docs": sp.May[sp.GitRepo, sp.ReadOnly], "backend": sp.GitRepo, "goal": str},
        defaults={"goal": "Ship"},
    )


def test_nested_stub_both_spellings_and_data_have_one_identity():
    @sp.agent
    def revise(docs: sp.May[sp.GitRepo, sp.ReadOnly], backend: sp.GitRepo, goal: str = "Ship") -> None:
        """Read the docs.
        Edit backend.
        """
        ...  # noqa: PIE790 - the documented second spelling

    def other():
        @sp.agent
        def revise(
            docs: sp.May[sp.GitRepo, sp.ReadOnly], backend: sp.May[sp.GitRepo, sp.ReadWrite], goal: str = "Ship"
        ) -> None:
            """Read the docs.
            Edit backend.
            """

        return revise

    data = _data()
    assert data == revise == other() == sp.AgentSpec.from_bytes(data.canonical_bytes)
    params = data.contract.to_json()["parameters"]
    assert [p["grant"]["clauses"][0]["mutates"] for p in params[:2]] == [False, True]
    assert data.contract.bind_call((), {}, handle_slots={"docs": 1, "backend": 2}).arguments["goal"] == "Ship"
    assert data == sp.AgentSpec.from_contract("revise", data.contract)
    assert data != sp.AgentSpec.from_contract("revise2", data.contract)


@pytest.mark.parametrize("postponed", [True, False])
@pytest.mark.parametrize("copy_first", [True, False])
def test_equal_annotation_metadata_never_widens_a_read_only_signature(tmp_path, postponed, copy_first):
    # Isolate each typing cache to test the first spelling seen.
    source = (
        ("from __future__ import annotations\n" if postponed else "")
        + """
from dataclasses import replace
import shepherd as sp
from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
first = sp.May[sp.GitRepo, FIRST_METADATA]
@sp.agent
def review(repo: sp.May[sp.GitRepo, sp.ReadOnly]) -> None:
    """
        + "'''Review only.'''\n"
        + """
def body(repo: sp.May[sp.GitRepo, sp.ReadOnly]) -> None:
    'Review only.'
def task_body(repo: sp.May[sp.TaskRepo, replace(sp.ReadOnly)]) -> None:
    'Review only.'
for fn in [body, task_body]:
    actual = normalize_declaration(fn, intrinsic_policy={}, derive_policy=True)
    assert actual == review.contract
    assert actual.to_json()['intrinsic_policy'] == {'may_default': 'ReadOnly'}
    assert actual.to_json()['parameters'][0]['grant']['clauses'][0]['mutates'] is False
"""
    )
    script = tmp_path / "declarations.py"
    script.write_text(source.replace("FIRST_METADATA", "replace(sp.ReadOnly)" if copy_first else "sp.ReadOnly"))
    subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, check=True)


@pytest.mark.parametrize("postponed", [True, False])
def test_nested_annotations_cannot_shadow_imported_repository_grants(tmp_path, postponed):
    source = """
import shepherd as sp
from shepherd import GitRepo, agent
from types import SimpleNamespace

readonly = sp.May[GitRepo, sp.ReadOnly]

def local_type():
    GitRepo = readonly
    @sp.agent
    def inspect_docs(repo: GitRepo) -> None:
        'Inspect only.'

def outer_alias(sp):
    def nested():
        @agent
        def inspect_docs(repo: sp.GitRepo) -> None:
            'Inspect only.'
    nested()

def class_alias():
    class Tasks:
        sp = SimpleNamespace(GitRepo=readonly)
        @agent
        def inspect_docs(repo: sp.GitRepo) -> None:
            'Inspect only.'

for case in (local_type, lambda: outer_alias(SimpleNamespace(GitRepo=readonly)), class_alias):
    try:
        case()
    except ValueError as exc:
        assert 'shadowed agent annotation' in str(exc) and 'sp.AgentSpec' in str(exc)
    else:
        raise AssertionError('a read-only annotation was interpreted as read-write')

def valid():
    class Tasks:
        @agent
        def inspect_docs(repo: sp.May[GitRepo, sp.ReadOnly]) -> None:
            'Inspect only.'
    return Tasks.inspect_docs

assert valid() == sp.AgentSpec(name='inspect_docs', instructions='Inspect only.', parameters={'repo': readonly})
"""
    script = tmp_path / "nested.py"
    script.write_text(("from __future__ import annotations\n" if postponed else "") + source)
    subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, check=True)


def test_grants_are_checked_by_exact_value():
    assert grant_profile(replace(sp.ReadOnly)) == "readonly"
    assert grant_profile(replace(sp.ReadWrite)) == "readwrite"
    for marker in (replace(sp.ReadOnly, mutates=True), replace(sp.ReadWrite, binding_ref="foreign"), 1):
        with pytest.raises(ValueError, match="metadata"):
            grant_profile(marker)


def test_data_frozen_defaults_and_json_input():
    values = {"origin": ["example"]}
    parameters = {"source": dict}
    spec = sp.AgentSpec(name="describe", instructions="Summarize.", parameters=parameters, defaults={"source": values})
    values["origin"].clear()
    parameters.clear()
    assert spec.contract.bind_values().arguments == {"source": {"origin": ["example"]}}
    assert all("grant" not in p for p in spec.contract.to_json()["parameters"])
    assert spec == sp.AgentSpec.from_json(spec.to_json())
    with pytest.raises(ValueError, match="canonical"):
        sp.AgentSpec.from_bytes(spec.canonical_bytes + b" ")
    with pytest.raises(ValueError):
        sp.AgentSpec.from_bytes(b'{"schema":"a","schema":"a"}')
    forged = _data().to_json()
    forged["contract"]["parameters"][0]["grant"]["clauses"][0]["mutates"] = True
    with pytest.raises(ValueError, match="grant"):
        sp.AgentSpec.from_json(forged)
    with pytest.raises(ValueError):
        sp.AgentSpec.from_json({**spec.to_json(), "module": "example"})


@pytest.mark.parametrize("name", ["repo", "args", "bindings", "may", "placement", "runtime"])
def test_reserved_run_options(name):
    with pytest.raises(ValueError, match="reserved"):
        sp.AgentSpec(name="test", instructions="Record.", parameters={name: str})


def test_no_source_constructor_from_standard_input(tmp_path):
    subprocess.run(
        [sys.executable, "-I", "-"],
        cwd=tmp_path,
        text=True,
        check=True,
        input="""
import shepherd as sp, sys
assert sp.AgentSpec(name="answer", instructions="Explain.", parameters={}).name == "answer"
assert 'vcs_core' not in sys.modules
try:
    @sp.agent
    def my_stub() -> None:
        'Explain.'
except ValueError as exc:
    assert 'sp.AgentSpec' in str(exc)
else:
    raise AssertionError("accepted unverifiable source")
""",
    )
    assert not list(tmp_path.iterdir())


def test_invalid_shapes_without_deferred_evaluation():
    with pytest.raises(ValueError, match=r"sp\.AgentSpec"):

        @sp.agent
        def body() -> None:
            """Never return."""
            return None  # noqa: RET501 - negative syntax control

    with pytest.raises(ValueError, match=r"sp\.AgentSpec"):

        @sp.agent
        def result() -> str:
            """Returns text."""

    def fail():
        raise AssertionError("evaluated untrusted annotation")

    with pytest.raises(ValueError, match=r"sp\.AgentSpec"):

        @sp.agent
        def expression(param: fail()) -> None:
            """No annotation calls."""

    with pytest.raises(ValueError):
        sp.AgentSpec(name="x", instructions="Work.", parameters={"count": int}, defaults={"count": True})
    with pytest.raises(ValueError):
        sp.AgentSpec(name="x", instructions="Work.", parameters={"repo": "sp.GitRepo"})
    with pytest.raises(ValueError):
        sp.AgentSpec(name="x", instructions="x" * 65536, parameters={})
    with pytest.raises(ValueError):
        sp.AgentSpec(name="x", instructions="Work.", parameters={"repo": sp.GitRepo}, defaults={"repo": None})
