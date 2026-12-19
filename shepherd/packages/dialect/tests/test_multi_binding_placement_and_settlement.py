"""Unit cover for two per-binding rules that were only reachable through native Lane C runs.

Both rules are pure decisions over recorded per-binding authority, so they do not need a captured
runtime, a real run or a jail. Before this file their only proofs were `prepared_native` cases
(`test_lane_c_acceptance_gate.py` A5b, `test_lane_c_refute.py` T1b/T5a), which cost ~60s each and
left the rules uncovered whenever the fast dialect loop was the check that ran. See
docs/readiness/evidence/2026-09-19-sizing.md. These are additional cover, not a replacement: the
native cases still prove the rules hold on the real bind/run/jail/settlement path.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shepherd_dialect.workspace_control import RunStartError, WorkspaceControlError
from shepherd_dialect.workspace_control import workspace as workspace_module
from shepherd_dialect.workspace_control.workspace import (
    ShepherdWorkspace,
    _multi_binding_placement_decision,
)


def _staging(**authority_by_binding: str) -> SimpleNamespace:
    """Minimal staging stub exposing only what the placement decision reads."""
    return SimpleNamespace(
        decision=SimpleNamespace(
            repo_authority_by_binding=lambda: dict(authority_by_binding),
            may_profile_name="ReadWrite",
        )
    )


# ==========================================================================================
# Placement honesty: an unenforceable run must fail closed, never run mislabelled as advisory.
# ==========================================================================================


def test_advisory_is_refused_when_any_binding_is_readonly() -> None:
    """A ReadOnly grant is only enforceable at the syscall jail, so an explicit advisory request
    over a heterogeneous run must refuse rather than execute in process and label itself honest."""
    staging = _staging(docs="readwrite", backend="readonly")
    with pytest.raises(RunStartError, match="read-only binding"):
        _multi_binding_placement_decision("advisory", staging)


def test_auto_on_a_jail_less_host_refuses_a_readonly_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """`auto` degrades to advisory on a host without a jail. That degradation must still fail
    closed when a binding is ReadOnly, rather than silently running it unenforced."""
    monkeypatch.setattr(workspace_module, "native_jail_available", lambda: False)
    staging = _staging(docs="readwrite", backend="readonly")
    with pytest.raises(RunStartError, match="requires the syscall jail"):
        _multi_binding_placement_decision("auto", staging)


def test_authority_layer_permits_advisory_when_every_binding_is_writable() -> None:
    """The authority decision permits advisory; the selected executor can require a jail later."""
    decision = _multi_binding_placement_decision("advisory", _staging(docs="readwrite", backend="readwrite"))
    assert decision.resolved == "advisory"
    assert decision.initial_enforcement_basis == "explicit_advisory"


def test_auto_on_a_jail_less_host_is_provisionally_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a ReadOnly binding, authority selection remains advisory until executor validation."""
    monkeypatch.setattr(workspace_module, "native_jail_available", lambda: False)
    decision = _multi_binding_placement_decision("auto", _staging(docs="readwrite"))
    assert decision.resolved == "advisory"
    assert decision.initial_enforcement_basis == "auto_advisory"


# ==========================================================================================
# Any-writable settlement rule: adopting a whole delta requires one authorized writer.
# ==========================================================================================


def _output_with(per_binding: dict[str, object] | None, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub a run-owned output whose recorded per-binding authority is `per_binding`."""
    record = SimpleNamespace(authority_context=SimpleNamespace(per_binding_authority=per_binding))
    monkeypatch.setattr(workspace_module, "get_run", lambda _mg, _run_id: record)
    return SimpleNamespace(owner=SimpleNamespace(kind="run", run_id="run-1"))


@pytest.mark.parametrize("verb", ["select", "apply"])
def test_all_readonly_run_refuses_both_parent_mutating_verbs(verb: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every binding ReadOnly means nothing was authorized to mutate the workspace, so adopting
    the whole delta is refused. Both parent-mutating verbs must refuse, not only select."""
    output = _output_with({"docs": {"authority": "readonly"}, "backend": {"authority": "readonly"}}, monkeypatch)
    with pytest.raises(WorkspaceControlError, match="any-writable rule"):
        ShepherdWorkspace._refuse_readonly_multi_binding_mutation(SimpleNamespace(mg=object()), output, verb=verb)


def test_one_writable_binding_permits_settlement(monkeypatch: pytest.MonkeyPatch) -> None:
    """One ReadWrite binding is enough: the jail guarantees the delta holds only authorized writes."""
    output = _output_with({"docs": {"authority": "readwrite"}, "backend": {"authority": "readonly"}}, monkeypatch)
    ShepherdWorkspace._refuse_readonly_multi_binding_mutation(SimpleNamespace(mg=object()), output, verb="select")


def test_single_binding_run_is_untouched_by_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A v0.1 single-binding run records no per-binding authority, so the gate never engages."""
    output = _output_with(None, monkeypatch)
    ShepherdWorkspace._refuse_readonly_multi_binding_mutation(SimpleNamespace(mg=object()), output, verb="apply")


def test_a_non_run_output_is_untouched_by_the_rule() -> None:
    """The rule keys off run ownership; an output with no run owner is not a multi-binding delta."""
    output = SimpleNamespace(owner=SimpleNamespace(kind="snapshot", run_id=None))
    ShepherdWorkspace._refuse_readonly_multi_binding_mutation(SimpleNamespace(mg=object()), output, verb="select")
