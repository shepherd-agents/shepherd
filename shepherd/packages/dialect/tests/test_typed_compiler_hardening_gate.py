"""Strict-xfail regressions for the reopened typed-compiler hardening gate.

Each test asserts the DESIRED fail-closed behavior for one counterexample from the
2026-07-12 post-cut stop-condition audit (and the 2026-07-13 review additions), per
docs/engineering/execplans/2026-07-11-typed-task-compilation-and-identity.md
Milestones F/G/H. Open-milestone tests are ``xfail(strict=True)``: red against the
rough-cut tree (measured by ``spikes/260713-post-cut-audit-repro/spike.py``), and
closing a milestone flips its tests green, forcing marker removal — completion cannot
be claimed around them. The Milestone-H identity tests and the record-layer alias rule
flipped green with the 2026-07-13 record hardening and now run as plain regressions.

Do not weaken an assertion to make a test pass; the assertion IS the gate.
"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.task_contracts import (
    CompiledTaskContract,
    compile_task_contract_from_callable,
    compile_task_contract_from_source,
)
from shepherd_dialect.workspace_control.task_records import (
    ResolvedTaskNode,
    TaskDependencySpec,
    TaskRevisionSpec,
    canonical_record_digest,
)


def _compile(source: str, *, entrypoint: str = "work") -> CompiledTaskContract:
    return compile_task_contract_from_source(module_name="example.tasks", qualname=entrypoint, source_text=source)


def _import_temp_module(tmp_path: Path, name: str, source: str):
    path = tmp_path / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        module = importlib.import_module(name)
    finally:
        sys.path.remove(str(tmp_path))
    return module, path


# --- Milestone F: restricted binding grammar and authority binding -------------------------------

_F = pytest.mark.xfail(
    strict=True,
    reason="Milestone F (contract/executable and authority-binding convergence) is open",
)


def test_bare_authority_name_without_source_binding_refuses() -> None:
    # Audit A1: no non-builtin symbol receives canonical meaning without a proven source
    # binding or an explicit versioned prelude. Spelling alone must never synthesize a grant.
    with pytest.raises(TaskRegistrationError):
        _compile("def work(repo: GitRepo) -> None:\n 'Do work.'\n")


def test_unsupported_reassignment_invalidates_prior_binding() -> None:
    # Audit A2: an unsupported assignment invalidates the prior binding rather than
    # leaving a stale canonical meaning behind.
    source = "from shepherd import GitRepo\nGitRepo = make_fake()\ndef work(repo: GitRepo) -> None:\n 'Do work.'\n"
    with pytest.raises(TaskRegistrationError):
        _compile(source)


def test_post_definition_entrypoint_rebinding_refuses() -> None:
    # Audit A3: the captured module must have one final entrypoint binding that still
    # names the compiled function.
    source = (
        "from shepherd import GitRepo\n"
        "def work(repo: GitRepo) -> None:\n 'Do work.'\n"
        "def _other(repo) -> None:\n 'Other.'\n"
        "work = _other\n"
    )
    with pytest.raises(TaskRegistrationError):
        _compile(source)


def test_unknown_decorator_on_entrypoint_refuses() -> None:
    # Audit A3: unknown decorators refuse; only explicitly tested transparent authoring
    # decorators may be stripped or corroborated.
    source = "from shepherd import GitRepo\n@totally_unknown_decorator\ndef work(repo: GitRepo) -> None:\n 'Do work.'\n"
    with pytest.raises(TaskRegistrationError):
        _compile(source)


def test_type_checking_guarded_import_refuses_when_contract_depends_on_it() -> None:
    # Pinned contract: the 0.4 grammar recognizes only unconditional top-level imports;
    # conditional bindings refuse when the entrypoint contract depends on them.
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from shepherd import GitRepo\n"
        "def work(repo: GitRepo) -> None:\n 'Do work.'\n"
    )
    with pytest.raises(TaskRegistrationError):
        _compile(source)


def test_function_def_shadowing_invalidates_seeded_name() -> None:
    # Review E1: every top-level binding statement class either enters the grammar or
    # invalidates the name — a local `def GitRepo()` must not leave shepherd.GitRepo live.
    source = "def GitRepo():\n return object()\ndef work(repo: GitRepo) -> None:\n 'Do work.'\n"
    with pytest.raises(TaskRegistrationError):
        _compile(source)


def test_ann_assign_shadowing_invalidates_seeded_name() -> None:
    # Review E2: AnnAssign is a binding statement like any other.
    source = "GitRepo: object = make_fake()\ndef work(repo: GitRepo) -> None:\n 'Do work.'\n"
    with pytest.raises(TaskRegistrationError):
        _compile(source)


@_F
def test_wrapped_spoof_refuses_at_callable_ingress(tmp_path: Path) -> None:
    # Review E3: a decorator-set __wrapped__ must not steer compilation to a different
    # function's source; registration proves contract source and launch callable are one binding.
    source = (
        "from shepherd import GitRepo\n"
        'def target(repo: "GitRepo") -> None:\n    """Target contract."""\n'
        "def wrapper(*args, **kwargs):\n"
        '    """Executes something else entirely."""\n'
        "wrapper.__wrapped__ = target\n"
    )
    module, _ = _import_temp_module(tmp_path, "hardening_gate_e3_mod", source)
    try:
        with pytest.raises(TaskRegistrationError):
            compile_task_contract_from_callable(module.wrapper)
    finally:
        sys.modules.pop("hardening_gate_e3_mod", None)


@_F
def test_source_drift_between_import_and_registration_refuses(tmp_path: Path) -> None:
    # Review E4: callable ingress reads the file's current bytes; if they no longer match
    # the imported definition, registration must refuse rather than describe unseen code.
    original = 'from shepherd import GitRepo\ndef work(repo: "GitRepo") -> None:\n    """One parameter."""\n'
    drifted = 'from shepherd import GitRepo\ndef work(repo: "GitRepo", extra: str = "x") -> None:\n    """Two parameters."""\n'
    module, path = _import_temp_module(tmp_path, "hardening_gate_e4_mod", original)
    try:
        path.write_text(drifted, encoding="utf-8")
        with pytest.raises(TaskRegistrationError):
            compile_task_contract_from_callable(module.work)
    finally:
        sys.modules.pop("hardening_gate_e4_mod", None)


# --- Milestone G: alias grammar (the graph-authority race lives in the G milestone) --------------
# The record-layer alias rule closed with Milestone H's record hardening (2026-07-13); the
# graph-authority race regression remains Milestone G work.


def test_dotted_local_alias_refuses_before_persistence() -> None:
    # Audit: while `.` is a path separator, dotted local aliases refuse at typed-record
    # construction, not only during graph construction.
    with pytest.raises((TaskRegistrationError, ValueError)):
        TaskRevisionSpec(
            contract_digest="sha256:" + "a" * 64,
            artifact_digest="sha256:" + "b" * 64,
            declared_dependencies={"a.b": TaskDependencySpec(task_id="x")},
        )


# --- Milestone H: deep-immutable, cross-validated identity (closed 2026-07-13) -------------------


def test_task_revision_identity_is_detached_from_caller_state() -> None:
    # Audit B1: identity-bearing values are deeply immutable after construction; a
    # caller-owned mapping must not be able to move a digest.
    dependencies = {"child": TaskDependencySpec(task_id="t1")}
    spec = TaskRevisionSpec(
        contract_digest="sha256:" + "a" * 64,
        artifact_digest="sha256:" + "b" * 64,
        declared_dependencies=dependencies,
    )
    before = spec.digest
    dependencies["smuggled"] = TaskDependencySpec(task_id="t2")
    assert spec.digest == before


def test_digest_slots_refuse_non_digest_strings() -> None:
    # Audit B3: digest citations use family-specific value types or an equivalently
    # strict tagged representation, not interchangeable non-empty strings.
    with pytest.raises((TypeError, ValueError)):
        ResolvedTaskNode(
            task_id="t",
            version="v1",
            task_revision_digest="not-a-digest",
            contract_digest="also-not",
            artifact_digest="nope",
            task_attestation_digest="still-no",
        )


def test_verified_lock_constructor_cross_validates_record_layers() -> None:
    # Audit B2: one pure constructor proves revision-to-contract, revision-to-artifact,
    # and node-to-attestation consistency. Executable admission is separately effectful.
    from shepherd_dialect.workspace_control.prepared_task_records import prepared_task_lock

    with pytest.raises((TypeError, ValueError)):
        prepared_task_lock(
            node=ResolvedTaskNode(
                task_id="t",
                version="v1",
                task_revision_digest="sha256:" + "1" * 64,
                contract_digest="sha256:" + "2" * 64,
                artifact_digest="sha256:" + "3" * 64,
                task_attestation_digest="sha256:" + "4" * 64,
            ),
        )


def test_canonical_json_refuses_non_finite_numbers() -> None:
    # Pinned contract: canonical JSON refuses non-finite numbers and unsupported values.
    with pytest.raises((TypeError, ValueError)):
        canonical_record_digest({"schema": "example.v1", "value": float("nan")})


def test_type_node_metadata_is_detached_from_caller_state() -> None:
    # Audit B1, contract family: a CanonicalTypeNode must not expose caller-owned
    # mappings as identity state.
    from shepherd_dialect.workspace_control.task_contracts import CanonicalTypeNode

    metadata = {"kind": "gitrepo_grant", "profile": "readonly"}
    node = CanonicalTypeNode(
        kind="annotated",
        args=(CanonicalTypeNode(kind="name", symbol="shepherd.GitRepo"),),
        metadata=(metadata,),
    )
    before = node.to_json()
    metadata["profile"] = "readwrite"
    assert node.to_json() == before
