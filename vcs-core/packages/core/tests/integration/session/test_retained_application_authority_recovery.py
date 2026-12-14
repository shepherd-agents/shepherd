# under-test: vcs_core._retained_output_application
"""Recovery of a genuine sibling merge before, during and after publication."""

from __future__ import annotations

import copy
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import vcs_core._retained_output_application as application
from vcs_core import InvalidRepositoryStateError, VcsCore
from vcs_core.runtime_api import AuthorityDecision
from vcs_core.testing import (
    DEFAULT_WORKSPACE_STORE_ID,
    operation_journal_ref,
    permission_plan_digest,
    read_pending_authority_settlement,
    read_retained_output_settlement,
    read_world_workspace_file,
    write_pending_authority_settlement,
)

from ...support.retained_authority import _OPTIONS, _PLAN, _SETTLEMENT, _authority_fields, _open, _writer

_APPLICATION_PLAN = copy.deepcopy(_PLAN)
_APPLICATION_PLAN["assignments"][0]["route"] = "retained_output_application"
_APPLICATION_OPTIONS = {
    **_OPTIONS,
    "permission_plan_digest": permission_plan_digest(_APPLICATION_PLAN),
    "permission_plan_descriptor": _APPLICATION_PLAN,
}


def _select_sibling(mg: VcsCore) -> None:
    sibling = mg.fork(mg.ground, "sibling", hints={"isolated": True})
    mg.exec("filesystem", "write", scope=sibling, path="sibling.txt", content=b"sibling\n")
    mg.seal(sibling)
    mg.select_retained_output("sibling", parent=mg.ground)


_BEFORE_CANDIDATE = {"_publish_application_world", "create_prepared_driver_candidate_bundle"}
_BEFORE_JOURNAL = {"plan_candidate_selection", "open_operation_journal"}
_BEFORE_FINALIZATION = {"record_operation_prepared", "record_operation_finalized"}


def _interrupt_application(
    mg: VcsCore,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    *,
    authority: str = "original_authority",
) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("injected application stop")

    with monkeypatch.context() as fault:
        if boundary in {
            "create_prepared_driver_candidate_bundle",
            *_BEFORE_JOURNAL,
            *_BEFORE_FINALIZATION,
            "create_world_from_prepared",
            "record_operation_world_committed",
            "record_operation_publishing",
            "advance_publication",
        }:
            fault.setattr(mg._world_storage(), boundary, fail)
        else:
            fault.setattr(application, boundary, fail)
        with pytest.raises(OSError, match="injected application stop"):
            mg.apply_retained_output(
                "writer",
                parent=mg.ground,
                decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                **{**_APPLICATION_OPTIONS, "authority_operation_id": authority},
            )
    return read_pending_authority_settlement(mg.store.repo_path, f"{authority}_settlement")


@pytest.mark.parametrize(
    ("boundary", "entry"),
    [
        ("_publish_application_world", "recover"),
        ("create_prepared_driver_candidate_bundle", "recover"),
        ("plan_candidate_selection", "recover"),
        ("open_operation_journal", "recover"),
        ("record_operation_prepared", "recover"),
        ("record_operation_finalized", "recover"),
        ("create_world_from_prepared", "recover"),
        ("record_operation_world_committed", "recover"),
        ("record_operation_publishing", "recover"),
        ("advance_publication", "recover"),
        ("_write_application_settlement", "fresh-process"),
        ("_write_application_settlement", "apply"),
        ("_write_application_settlement", "release"),
        ("update_pending_authority_settlement", "recover"),
        ("clear_pending_authority_transaction", "recover"),
    ],
)
def test_sibling_application_reopens_and_continues_after_authority_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, entry: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    root = tmp_path / "workspace"
    mg, receipt_ref = _writer(root)
    try:
        _select_sibling(mg)
        before = mg.world_oid(mg.ground)
        pending = _interrupt_application(mg, monkeypatch, boundary)
        stopped = mg.world_oid(mg.ground)
        original = read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True)
        if boundary == "_publish_application_world":
            with pytest.raises(InvalidRepositoryStateError, match="recover_authority_settlements"):
                mg.discard_retained_output("writer", parent=mg.ground)
        if boundary == "_write_application_settlement":
            assert original is None
            assert stopped is not None
            assert stopped != before
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    if entry == "fresh-process":
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
from support.retained_authority import _SETTLEMENT, _open
mg = _open(Path(sys.argv[1]))
try:
    assert mg.world_oid(mg.ground) == sys.argv[2]
    assert mg.recover_authority_settlements() == (_SETTLEMENT,)
    assert mg.recover_authority_settlements() == ()
    assert mg.world_oid(mg.ground) == sys.argv[2]
finally:
    mg.deactivate(warn_on_open_scopes=False)
""",
                str(root),
                stopped,
            ],
            cwd=Path(__file__).resolve().parents[2],
            check=True,
        )
    mg = _open(root)
    try:
        assert mg.world_oid(mg.ground) == stopped
        if entry == "apply":
            result = mg.apply_retained_output("writer", parent=mg.ground)
            assert (
                _authority_fields(result)
                == _authority_fields(result.settlement)
                == ("original_authority", _SETTLEMENT, "allowed")
            )
        elif entry == "release":
            with pytest.raises(InvalidRepositoryStateError, match="already settled"):
                mg.release_retained_output("writer", parent=mg.ground)
            assert _authority_fields(read_retained_output_settlement(mg.store, receipt_ref)) == (
                "original_authority",
                _SETTLEMENT,
                "allowed",
            )
        if entry != "fresh-process":
            assert mg.recover_authority_settlements() == (_SETTLEMENT,)
        assert mg.recover_authority_settlements() == ()
        history = mg.resolve_operation_history(_SETTLEMENT, scope=mg.ground)
        (terminal,) = [
            commit.metadata
            for commit in history.commits
            if commit.metadata.get("type") == "RetainedOutputAuthoritySettlement"
        ]
        assert terminal["application_operation_id"] == pending.application_operation_id
        assert terminal["decision_ids"] == list(pending.decision_ids)
        assert terminal["permission_plan_descriptor"] == _APPLICATION_PLAN
        if boundary in _BEFORE_CANDIDATE | _BEFORE_JOURNAL | _BEFORE_FINALIZATION:
            assert terminal["settlement"] == "not_applied"
            assert terminal["commit_outcome"] == "commit_failed_non_authority"
            assert mg.world_oid(mg.ground) == before == stopped
            assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
            retry = mg.apply_retained_output(
                "writer",
                parent=mg.ground,
                decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="new_decision"),
                **{**_APPLICATION_OPTIONS, "authority_operation_id": "new_authority"},
            )
            expected = pending.application_operation_id
            if boundary in _BEFORE_JOURNAL | _BEFORE_FINALIZATION:
                expected += "_retry_1"
            assert retry.settlement.operation_id == expected
            assert retry.authority_operation_id == "new_authority"
        else:
            assert terminal["settlement"] == terminal["commit_outcome"] == "applied"
            receipt = read_retained_output_settlement(mg.store, receipt_ref)
            assert _authority_fields(receipt) == ("original_authority", _SETTLEMENT, "allowed")
            assert receipt.operation_id == pending.application_operation_id
            assert receipt.parent_world_before == before == pending.parent_world_before
            assert receipt.parent_world_after == mg.world_oid(mg.ground) != before
            if stopped != before:
                assert receipt.parent_world_after == stopped
            if original is not None:
                assert original == receipt
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        assert receipt.action == "applied"
        assert receipt.applied_head != receipt.candidate_head
        (row,) = mg.list_retained_outputs(parent=mg.ground, state="applied")
        assert row.settlement == receipt
        with pytest.raises(InvalidRepositoryStateError, match="already settled"):
            mg.apply_retained_output("writer", parent=mg.ground)
    finally:
        mg.deactivate(warn_on_open_scopes=False)

    mg = _open(root)
    try:
        assert mg.recover_authority_settlements() == ()
        assert read_retained_output_settlement(mg.store, receipt_ref) == receipt
        successor = mg.fork(mg.ground, "successor", hints={"isolated": True})
        world = mg.world_oid(successor)
        assert world is not None
        first = read_world_workspace_file(mg._world_storage(), world, "sibling.txt")
        second = read_world_workspace_file(mg._world_storage(), world, "candidate.txt")
        assert first == b"sibling\n"
        assert second == b"selected\n"
        mg.exec("filesystem", "write", scope=successor, path="third.txt", content=first + second)
        assert mg.seal(successor).handoff.changed_paths == ("third.txt",)
        for path, content in (
            ("sibling.txt", b"sibling\n"),
            ("candidate.txt", b"selected\n"),
            ("third.txt", b"sibling\nselected\n"),
        ):
            assert mg.read_retained_workspace_file("successor", path) == (content, 0o100644)
        mg.select_retained_output("successor", parent=mg.ground)
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize(
    "field", ["decision_ids", "parent_world_before", "parent_world_after", "application_operation_id"]
)
def test_application_conflict_preserves_original_world_and_recovery_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        _select_sibling(mg)
        pending = _interrupt_application(mg, monkeypatch, "_write_application_settlement")
        published = mg.world_oid(mg.ground)
        with pytest.raises(InvalidRepositoryStateError, match="original authority"):
            mg.apply_retained_output("writer", parent=mg.ground, authority_operation_id="different")
        changed = replace(pending, **{field: ("other",) if field == "decision_ids" else pending.scope_world_id})
        write_pending_authority_settlement(mg.store.repo_path, changed)
        with pytest.raises(InvalidRepositoryStateError):
            mg.recover_authority_settlements()
        assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == changed
        assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
        assert mg.world_oid(mg.ground) == published
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_application_refuses_conflicting_receipt_after_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        _select_sibling(mg)
        write = application.write_retained_output_settlement

        def contradictory_receipt(store: Any, receipt: Any) -> None:
            write(store, replace(receipt, authority_operation_id="other"))
            raise OSError("receipt interrupted")

        with monkeypatch.context() as fault:
            fault.setattr(application, "write_retained_output_settlement", contradictory_receipt)
            with pytest.raises(OSError, match="receipt interrupted"):
                mg.apply_retained_output(
                    "writer",
                    parent=mg.ground,
                    decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="original_allowed"),
                    **_APPLICATION_OPTIONS,
                )
        pending = read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT)
        receipt = read_retained_output_settlement(mg.store, receipt_ref)
        with pytest.raises(InvalidRepositoryStateError, match="receipt contradicts"):
            mg.recover_authority_settlements()
        assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == pending
        assert read_retained_output_settlement(mg.store, receipt_ref) == receipt
        assert mg.world_oid(mg.ground) == receipt.parent_world_after
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_repeated_application_stops_keep_each_prepared_candidate_and_reject_redirection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VCS_CORE_NESTED_OPERATIONS", "1")
    mg, receipt_ref = _writer(tmp_path / "workspace")
    try:
        _select_sibling(mg)
        retained = mg.retained_workspace_handle("writer")
        parent = mg.world_oid(mg.ground)
        manager = mg._world_storage()
        store = manager.store(DEFAULT_WORKSPACE_STORE_ID)
        pending = _interrupt_application(mg, monkeypatch, "open_operation_journal")
        logical = pending.application_operation_id
        first = application.candidate_ref(logical, retained.binding)
        first_head = store.repo.references[first].target
        assert operation_journal_ref("open", logical) not in manager.world_store.repo.references

        # A valid candidate belonging to a different producer is no reason
        # to skip this attempt or to retire the original recovery record.
        store.repo.references[first].set_target(retained.head)
        with pytest.raises(InvalidRepositoryStateError, match="application attempt"):
            mg.recover_authority_settlements()
        assert read_pending_authority_settlement(mg.store.repo_path, _SETTLEMENT) == pending
        assert mg.world_oid(mg.ground) == parent
        assert read_retained_output_settlement(mg.store, receipt_ref, missing_ok=True) is None
        store.repo.references[first].set_target(first_head)
        assert mg.recover_authority_settlements() == (_SETTLEMENT,)

        again = _interrupt_application(mg, monkeypatch, "plan_candidate_selection", authority="second")
        assert again.application_operation_id == logical
        second = application.candidate_ref(f"{logical}_retry_1", retained.binding)
        second_head = store.repo.references[second].target
        assert mg.recover_authority_settlements() == ("second_settlement",)
        assert mg.recover_authority_settlements() == ()
        assert mg.world_oid(mg.ground) == parent
        assert mg.retained_workspace_handle("writer") == retained

        result = mg.apply_retained_output(
            "writer",
            parent=mg.ground,
            decide=lambda _request: AuthorityDecision(outcome="allowed", reason_code="third_decision"),
            **{**_APPLICATION_OPTIONS, "authority_operation_id": "third"},
        )
        assert result.settlement.operation_id == f"{logical}_retry_2"
        assert result.settlement.candidate_head == retained.head
        assert result.authority_operation_id == "third"
        assert store.repo.references[first].target == first_head
        assert store.repo.references[second].target == second_head
        assert mg.recover_authority_settlements() == ()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
