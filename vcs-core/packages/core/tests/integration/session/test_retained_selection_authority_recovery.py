# under-test: vcs_core._retained_output_selection
"""Published selection and original authority evidence converge in every recovery order."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import vcs_core._retained_output_selection as selection_module
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core.runtime_api import AuthorityDecision
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import (
    permission_plan_digest,
    read_pending_authority_settlement,
    read_retained_output_settlement,
    retained_output_settlement_ref,
    write_pending_authority_settlement,
)

_PLAN = {
    "schema": "shepherd.permission-plan.v1",
    "fallback": "enforce",
    "assignments": [
        {
            "monitor": "carrier_check_at_commit",
            "timing": "commit",
            "route": "retained_output_selection",
            "completeness_basis": "real selected tree",
            "tamper_basis": "coordinator settlement",
            "confinement": None,
            "evidence": {
                "effective_match_digest": "original-match",
                "authority_surface_plan_digest": "original-surface",
            },
        }
    ],
}
_OPTIONS = {
    "authority_operation_id": "original_authority",
    "effective_match_digest": "original-match",
    "authority_surface_plan_digest": "original-surface",
    "permission_plan_digest": permission_plan_digest(_PLAN),
    "permission_plan_descriptor": _PLAN,
}
_SETTLEMENT = "original_authority_settlement"


def _open(root: Path) -> VcsCore:
    root.mkdir(parents=True, exist_ok=True)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store, workspace=root, config={"backend": "copy"})
    mg = VcsCore(
        str(root),
        substrates=[MarkerSubstrate(context), FilesystemSubstrate(context), TaskTraceSubstrateDriver()],
        store=store,
    )
    mg.activate()
    return mg


def _writer(root: Path) -> tuple[VcsCore, str]:
    initial = _open(root)
    try:
        initial.exec("filesystem", "write", scope=initial.ground, path="base.txt", content=b"baseline\n")
    finally:
        initial.deactivate(warn_on_open_scopes=False)
    mg = _open(root)
    writer = mg.fork(mg.ground, "writer", hints={"isolated": True})
    mg.exec("filesystem", "write", scope=writer, path="candidate.txt", content=b"selected\n")
    sealed = mg.seal(writer)
    receipt_ref = retained_output_settlement_ref(
        scope_name=sealed.handoff.scope_name,
        scope_instance_id=sealed.handoff.scope_instance_id,
        binding=sealed.handoff.binding,
        candidate_id=sealed.handoff.candidate_id,
    )
    return mg, receipt_ref


def _authority_fields(receipt: Any) -> tuple[str | None, str | None, str | None]:
    return receipt.authority_operation_id, receipt.authority_settlement_operation_id, receipt.authority_outcome


def _interrupt_receipt(mg: VcsCore, monkeypatch: pytest.MonkeyPatch) -> Any:
    with monkeypatch.context() as fault:

        def fail_receipt(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("injected receipt failure")

        fault.setattr(selection_module, "write_retained_output_settlement", fail_receipt)
        with pytest.raises(OSError, match="injected receipt failure"):
            mg.select_retained_output(
                "writer",
                parent=mg.ground,
                decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                **_OPTIONS,
            )
    return read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT)


@pytest.mark.parametrize("outcome", ["allowed", "denied", "refused"])
@pytest.mark.parametrize("reopen", [False, True])
def test_terminal_authority_cleanup_reuses_exact_original_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, reopen: bool
) -> None:
    """A failed cleanup after durable terminal evidence must not duplicate the operation."""
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    root = tmp_path / "workspace"
    mg, receipt_ref = _writer(root)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(
                selection_module,
                "clear_pending_authority_transaction",
                lambda *_args: (_ for _ in ()).throw(OSError("terminal cleanup failed")),
            )
            with pytest.raises(OSError, match="terminal cleanup failed"):
                mg.select_retained_output(
                    "writer",
                    parent=mg.ground,
                    decide=lambda _request: AuthorityDecision(outcome=outcome, reason_code="original_decision"),
                    **_OPTIONS,
                )
        before_world = mg.world_oid(mg.ground)
        before_history = mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground)
        before_receipt = read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True)
        assert (before_receipt is None) == (outcome != "allowed")
        if reopen:
            mg.deactivate(warn_on_open_scopes=False)
            mg = _open(root)
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == ()
        assert mg.world_oid(mg.ground) == before_world
        assert mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground) == before_history
        assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) == before_receipt
        assert mg.list_authority_settlement_pending() == ()
        mg.exec("filesystem", "write", scope=mg.ground, path="after-cleanup.txt", content=b"next operation\n")
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize(
    "field",
    [
        "authority_operation_id",
        "selection_operation_id",
        "cohort_id",
        "candidate_digest",
        "outcome",
        "settlement",
        "commit_outcome",
        "decision_ids",
        "reason_code",
        "permission_plan_digest",
        "permission_plan_descriptor",
        "authority_context",
        "parent",
    ],
)
def test_terminal_authority_mismatch_preserves_pending_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """An existing terminal operation only authorizes cleanup if its original evidence agrees."""
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, _receipt_ref = _writer(tmp_path / "workspace")
    try:
        with monkeypatch.context() as fault:
            fault.setattr(
                selection_module,
                "clear_pending_authority_transaction",
                lambda *_args: (_ for _ in ()).throw(OSError("terminal cleanup failed")),
            )
            with pytest.raises(OSError, match="terminal cleanup failed"):
                mg.select_retained_output(
                    "writer",
                    parent=mg.ground,
                    decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_decision"),
                    **_OPTIONS,
                )
        original = mg.resolve_operation_history

        def contradictory_history(selector: str, **kwargs: Any) -> Any:
            history = original(selector, **kwargs)
            if selector != _SETTLEMENT:
                return history
            history = copy.deepcopy(history)
            if field == "parent":
                return replace(history, summary=replace(history.summary, world_ref="refs/vcscore/wrong-parent"))
            effect = next(
                commit.metadata
                for commit in history.commits
                if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
            )
            effect[field] = "contradictory original evidence"
            return history

        before_world = mg.world_oid(mg.ground)
        monkeypatch.setattr(mg, "resolve_operation_history", contradictory_history)
        with pytest.raises(InvalidRepositoryStateError, match="terminal authority disagrees"):
            mg.recover_authority_settlements()
        assert mg.world_oid(mg.ground) == before_world
        assert mg.list_authority_settlement_pending() == (_SETTLEMENT,)
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("order", ["retry_then_recover", "recover_then_retry", "receipt_then_phase_failure"])
@pytest.mark.parametrize("reopen", [False, True])
def test_published_selection_recovers_original_authority_in_every_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, reopen: bool
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    root = tmp_path / "workspace"
    mg, receipt_ref = _writer(root)
    decisions = []

    def decide(request: Any) -> AuthorityDecision:
        decisions.append(request.request_id)
        return AuthorityDecision(outcome="allowed", reason_code="original_allowed")

    try:
        with monkeypatch.context() as fault:
            if order == "receipt_then_phase_failure":
                original = selection_module.update_pending_authority_settlement

                def fail_phase(*args: Any, **kwargs: Any) -> Any:
                    if kwargs.get("phase") == "adopted":
                        raise OSError("injected pending phase failure")
                    return original(*args, **kwargs)

                fault.setattr(selection_module, "update_pending_authority_settlement", fail_phase)
            else:

                def fail_receipt(*_args: Any, **_kwargs: Any) -> None:
                    raise OSError("injected receipt failure")

                fault.setattr(selection_module, "write_retained_output_settlement", fail_receipt)
            with pytest.raises(OSError, match="injected"):
                mg.select_retained_output("writer", parent=mg.ground, decide=decide, **_OPTIONS)
        published_world = mg.world_oid(mg.ground)
        pending = read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT)
        assert pending.phase == "pending_action"
        assert pending.selection_operation_id is not None
        if reopen:
            mg.deactivate(warn_on_open_scopes=False)
            mg = _open(root)

        if order == "retry_then_recover":
            retry = mg.select_retained_output("writer", parent=mg.ground)
            assert _authority_fields(retry.settlement) == ("original_authority", _SETTLEMENT, "allowed")
            assert retry.settlement.operation_id == pending.selection_operation_id
        elif order == "receipt_then_phase_failure":
            with pytest.raises(InvalidRepositoryStateError, match="already settled"):
                mg.select_retained_output("writer", parent=mg.ground)

        assert mg.list_authority_settlement_pending() == (_SETTLEMENT,)
        with pytest.raises(InvalidRepositoryStateError, match="pending authority settlement"):
            mg.fork(mg.ground, "blocked-before-recovery")
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == ()
        assert mg.list_authority_settlement_pending() == ()
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        assert receipt.action == "selected"
        assert receipt.parent_world_after == published_world
        assert _authority_fields(receipt) == ("original_authority", _SETTLEMENT, "allowed")
        assert mg.world_oid(mg.ground) == published_world
        assert mg.read_retained_workspace_file("writer", "candidate.txt") == (b"selected\n", 0o100644)
        history = mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground)
        effects = [
            commit.metadata
            for commit in history.commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        ]
        assert len(effects) == 1
        terminal = effects[0]
        assert terminal["outcome"] == "allowed"
        assert terminal["settlement"] == terminal["commit_outcome"] == "selected"
        assert terminal["selection_operation_id"] == pending.selection_operation_id
        assert terminal["candidate_digest"] == pending.candidate_digest
        assert terminal["decision_ids"] == list(pending.decision_ids)
        assert terminal["permission_plan_digest"] == _OPTIONS["permission_plan_digest"]
        assert terminal["permission_plan_descriptor"] == _PLAN
        assert len(decisions) == 1
        with pytest.raises(InvalidRepositoryStateError, match="already settled"):
            mg.select_retained_output("writer", parent=mg.ground)
        next_scope = mg.fork(mg.ground, "next-independent-operation", hints={"isolated": True})
        mg.discard(next_scope)
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize(
    "field",
    [
        "candidate_digest",
        "authority_operation_id",
        "decision_ids",
        "parent_world_before",
        "missing-input",
        "parent_scope_ref",
        "permission-plan",
    ],
)
def test_conflicting_original_authority_evidence_refuses_without_clearing_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        pending = _interrupt_receipt(mg, monkeypatch)
        published = mg.world_oid(mg.ground)
        if field == "decision_ids":
            changed = replace(pending, decision_ids=("different-decision",))
        elif field == "parent_world_before":
            changed = replace(pending, parent_world_before=pending.scope_world_id)
        elif field == "missing-input":
            changed = replace(pending, parent_world_before=None)
        elif field == "permission-plan":
            plan = copy.deepcopy(_PLAN)
            plan["assignments"][0]["completeness_basis"] = "replacement evidence"
            changed = replace(
                pending, permission_plan_digest=permission_plan_digest(plan), permission_plan_descriptor=plan
            )
        else:
            changed = replace(pending, **{field: "different"})
        write_pending_authority_settlement(mg.store.repo_path, changed)
        with pytest.raises((InvalidRepositoryStateError, ValueError)):
            mg.recover_authority_settlements()
        assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == changed
        assert mg.world_oid(mg.ground) == published
        assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
        assert mg.read_retained_workspace_file("writer", "candidate.txt") == (b"selected\n", 0o100644)
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("changed_identity", ["target", "input", "caller-authority"])
def test_retry_refuses_conflicting_attempt_or_caller_identity_before_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_identity: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        pending = _interrupt_receipt(mg, monkeypatch)
        published = mg.world_oid(mg.ground)
        options = {}
        if changed_identity == "caller-authority":
            options["authority_operation_id"] = "replacement-authority"
        else:
            manager = mg._world_storage()
            manager.open_operation_journal(
                operation_id=f"{pending.selection_operation_id}_retry_1",
                operation_kind="retained-output-selection",
                target_ref="refs/vcscore/scopes/different" if changed_identity == "target" else mg.ground.ref,
                input_world_oid=pending.scope_world_id if changed_identity == "input" else pending.parent_world_before,
            )
        with pytest.raises(InvalidRepositoryStateError, match="original"):
            mg.select_retained_output("writer", parent=mg.ground, **options)
        assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == pending
        assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
        assert mg.world_oid(mg.ground) == published
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_retry_attempt_receipt_preserves_original_authority_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    finalizer = selection_module.WorldAuthorityFinalizer
    original = finalizer.publish_or_recover
    try:

        def interrupted_attempts(self: Any, **kwargs: Any) -> Any:
            manager = mg._world_storage()
            for suffix in ("", "_retry_1"):
                operation_id = kwargs["operation_id"] + suffix
                manager.open_operation_journal(
                    operation_id=operation_id,
                    operation_kind="retained-output-selection",
                    target_ref=kwargs["target_ref"],
                    input_world_oid=kwargs["expected_input_world_oid"],
                )
                manager.fail_operation_journal(operation_id, error="injected pre-finalization failure")
                manager.archive_operation_journal(operation_id)
            return original(self, **kwargs)

        with monkeypatch.context() as attempts:
            attempts.setattr(finalizer, "publish_or_recover", interrupted_attempts)
            pending = _interrupt_receipt(mg, monkeypatch)
        retry = mg.select_retained_output("writer", parent=mg.ground)
        assert retry.settlement.operation_id == f"{pending.selection_operation_id}_retry_2"
        assert _authority_fields(retry.settlement) == ("original_authority", _SETTLEMENT, "allowed")
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert read_retained_output_settlement(mg.store, receipt_ref) == retry.settlement
        history = mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground)
        terminal = next(
            commit.metadata
            for commit in history.commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        )
        assert terminal["selection_operation_id"] == pending.selection_operation_id
        assert terminal["settlement"] == "selected"
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize(
    "boundary", ["record_operation_finalized", "create_world_from_prepared", "advance_publication"]
)
def test_intermediate_attempt_uses_finalizer_before_terminal_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    before = mg.world_oid(mg.ground)
    try:
        with monkeypatch.context() as fault:

            def fail_boundary(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("injected journal boundary")

            fault.setattr(mg._world_storage(), boundary, fail_boundary)
            with pytest.raises(OSError, match="injected journal boundary"):
                mg.select_retained_output(
                    "writer",
                    parent=mg.ground,
                    decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                    **_OPTIONS,
                )
        assert mg.world_oid(mg.ground) == before
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        history = mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground)
        terminal = next(
            commit.metadata
            for commit in history.commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        )
        if boundary == "record_operation_finalized":
            assert terminal["settlement"] == "not_selected"
            assert terminal["commit_outcome"] == "commit_failed_non_authority"
            assert mg.world_oid(mg.ground) == before
            assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
        else:
            assert terminal["settlement"] == terminal["commit_outcome"] == "selected"
            assert mg.world_oid(mg.ground) != before
            assert _authority_fields(read_retained_output_settlement(mg.store, receipt_ref)) == (
                "original_authority",
                _SETTLEMENT,
                "allowed",
            )
        assert mg.list_authority_settlement_pending() == ()
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("contradictory_after", [False, True])
def test_adopted_pending_uses_original_receipt_if_before_field_predates_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contradictory_after: bool
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        with monkeypatch.context() as fault:

            def fail_terminal(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("injected terminal effect failure")

            fault.setattr(selection_module, "record_retained_output_authority_final_settlement", fail_terminal)
            with pytest.raises(OSError, match="injected terminal effect failure"):
                mg.select_retained_output(
                    "writer",
                    parent=mg.ground,
                    decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                    **_OPTIONS,
                )
        pending = read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT)
        assert pending.phase == "adopted"
        changed = replace(
            pending,
            parent_world_before=None,
            parent_world_after=pending.scope_world_id if contradictory_after else None,
        )
        write_pending_authority_settlement(mg.store.repo_path, changed)
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        if contradictory_after:
            with pytest.raises(InvalidRepositoryStateError, match="original receipt contradicts recorded output"):
                mg.recover_authority_settlements()
            assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == changed
            assert read_retained_output_settlement(mg.store, receipt_ref) == receipt
            return
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert read_retained_output_settlement(mg.store, receipt_ref) == receipt
        assert mg.list_authority_settlement_pending() == ()
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("verb", ["discard", "release", "apply"])
def test_other_settlement_entries_recover_selection_with_original_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        pending = _interrupt_receipt(mg, monkeypatch)
        published = mg.world_oid(mg.ground)
        with pytest.raises(InvalidRepositoryStateError, match="already settled"):
            if verb == "apply":
                mg.apply_retained_output("writer", parent=mg.ground)
            elif verb == "release":
                mg.release_retained_output("writer", parent=mg.ground)
            else:
                mg.discard_retained_output("writer", parent=mg.ground)
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        assert receipt.operation_id == pending.selection_operation_id
        assert _authority_fields(receipt) == ("original_authority", _SETTLEMENT, "allowed")
        assert mg.world_oid(mg.ground) == published
        assert mg.list_authority_settlement_pending() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == ()
        assert read_retained_output_settlement(mg.store, receipt_ref) == receipt
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_fresh_process_recovers_original_authority_then_readback_consumes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    root = tmp_path / "workspace"
    mg, receipt_ref = _writer(root)
    try:
        pending = _interrupt_receipt(mg, monkeypatch)
        published = mg.world_oid(mg.ground)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    script = """
import json
import sys
from pathlib import Path
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core.testing import read_pending_authority_settlement
from vcs_core.testing import read_retained_output_settlement
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
root = Path(sys.argv[1])
store = Store(str(root / '.vcscore'))
context = build_builtin_substrate_context(store, workspace=root, config={'backend': 'copy'})
mg = VcsCore(str(root), substrates=[MarkerSubstrate(context), FilesystemSubstrate(context),
             TaskTraceSubstrateDriver()], store=store)
mg.activate()
try:
    pending = read_pending_authority_settlement(store.repo_path, 'original_authority_settlement')
    before = mg.world_oid(mg.ground)
    try:
        mg.fork(mg.ground, 'blocked-before-original-recovery')
    except InvalidRepositoryStateError:
        pass
    else:
        raise AssertionError('original pending authority was not enforced')
    assert mg.recover_authority_settlements() == ('original_authority_settlement',)
    assert mg.recover_authority_settlements() == ()
    receipt = read_retained_output_settlement(store, sys.argv[2])
    assert receipt.authority_operation_id == pending.authority_operation_id == 'original_authority'
    assert receipt.authority_settlement_operation_id == pending.settlement_operation_id
    assert receipt.authority_outcome == pending.outcome == 'allowed'
    assert receipt.operation_id == pending.selection_operation_id
    assert receipt.parent_world_after == before == mg.world_oid(mg.ground)
    history = mg.resolve_operation_history(pending.settlement_operation_id, scope=mg.ground)
    effects = [commit.metadata for commit in history.commits
               if commit.metadata.get('type') == 'RetainedOutputAuthoritySettlement']
    assert len(effects) == 1
    terminal = effects[0]
    assert terminal['settlement'] == terminal['commit_outcome'] == 'selected'
    assert terminal['decision_ids'] == list(pending.decision_ids)
    assert terminal['permission_plan_digest'] == pending.permission_plan_digest
    assert terminal['permission_plan_descriptor'] == pending.permission_plan_descriptor
    assert mg.read_retained_workspace_file('writer', 'candidate.txt') == (b'selected\\n', 0o100644)
    next_scope = mg.fork(mg.ground, 'fresh-process-independent', hints={'isolated': True})
    mg.discard(next_scope)
    print(json.dumps({'world': before, 'authority': receipt.authority_operation_id,
                      'operation': receipt.operation_id, 'terminal': terminal['settlement']}))
finally:
    mg.deactivate(warn_on_open_scopes=False)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(root), receipt_ref],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(child.stdout) == {
        "world": published,
        "authority": "original_authority",
        "operation": pending.selection_operation_id,
        "terminal": "selected",
    }
    readback = _open(root)
    try:
        assert readback.recover_authority_settlements() == ()
        assert readback.world_oid(readback.ground) == published
        receipt = read_retained_output_settlement(readback.store, receipt_ref)
        assert _authority_fields(receipt) == ("original_authority", _SETTLEMENT, "allowed")
        with pytest.raises(InvalidRepositoryStateError, match="already settled"):
            readback.select_retained_output("writer", parent=readback.ground)
        assert readback.read_retained_workspace_file("writer", "candidate.txt") == (b"selected\n", 0o100644)
    finally:
        readback.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("entry", ["same-cohort-retry", "authority-recovery", "receipt-only-release"])
def test_candidate_set_publication_recovers_original_cohort_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        alternative = mg.fork(mg.ground, "alternative", hints={"isolated": True})
        mg.exec("filesystem", "write", scope=alternative, path="candidate.txt", content=b"alternative\n")
        alternative_seal = mg.seal(alternative)
        with monkeypatch.context() as fault:

            def fail_receipt(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("injected cohort receipt failure")

            fault.setattr(selection_module, "write_retained_output_settlement", fail_receipt)
            with pytest.raises(OSError, match="injected cohort receipt failure"):
                selection_module._select_retained_candidate_set(
                    mg,
                    "writer",
                    parent=mg.ground,
                    archived=("alternative",),
                    decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                    **_OPTIONS,
                )
        pending = read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT)
        published = mg.world_oid(mg.ground)
        assert published is not None
        if entry == "same-cohort-retry":
            retry = selection_module._select_retained_candidate_set(
                mg, "writer", parent=mg.ground, archived=("alternative",)
            )
            assert retry.settlement.operation_id == pending.selection_operation_id
            assert _authority_fields(retry.settlement) == ("original_authority", _SETTLEMENT, "allowed")
        elif entry == "receipt-only-release":
            with pytest.raises(InvalidRepositoryStateError, match="already settled"):
                mg.release_retained_output("writer", parent=mg.ground)
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == ()
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        assert _authority_fields(receipt) == ("original_authority", _SETTLEMENT, "allowed")
        world = mg._world_storage().read_world(published)
        outcomes = world.operation_final["candidate_outcomes"]
        assert any(
            item["candidate"] == alternative_seal.handoff.candidate_head and item["outcome"] == "archived"
            for item in outcomes
        )
        terminal = next(
            commit.metadata
            for commit in mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground).commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        )
        assert terminal["cohort_id"] == pending.cohort_id
        assert terminal["selection_operation_id"] == pending.selection_operation_id
        assert terminal["settlement"] == "selected"
        assert mg.world_oid(mg.ground) == published
        assert mg.read_retained_workspace_file("alternative", "candidate.txt") == (b"alternative\n", 0o100644)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
