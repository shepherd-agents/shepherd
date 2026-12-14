# under-test: vcs_core._world_operation_journal
"""Unit tests for private v2 world operation journals."""

from __future__ import annotations

import pygit2
import pytest
from vcs_core import (
    WORLD_TRANSITION_SCHEMA,
    InvalidRepositoryStateError,
    WorldSnapshot,
    canonical_bytes,
    canonical_digest,
)
from vcs_core import _world_operation_journal as journal_module
from vcs_core._ref_txn import UpdateRefStdinResult
from vcs_core._transition_kernel_records import CandidateCommitRecord, CandidateOutcomeRecord
from vcs_core._world_operation_builder import PreparedCandidateTupleRecord, PreparedWorldOperation
from vcs_core._world_operation_journal import (
    MAX_OPERATION_REQUEST_BYTES,
    OPERATION_JOURNAL_PATH,
    OPERATION_JOURNAL_SCHEMA,
)
from vcs_core._world_types import OperationFinalRecord, SubstrateHead
from vcs_core.git_store import create_commit_with_recovery, insert_tree_entry
from vcs_core.spi import SubstrateStoreIdentity
from vcs_core.testing import DEFAULT_GROUND_REF, SubstrateStoreSpec, WorldStorageManager, operation_journal_ref

from .world_vectors_v2_helpers import (
    attach_selection_evidence_ref,
    candidate_outcome_for_commit,
    create_prepared_candidate,
    operation_final_with_head_selections,
    selection_evidence_ref,
)


def _workspace_identity() -> SubstrateStoreIdentity:
    return SubstrateStoreIdentity(store_id="store_workspace", kind="filesystem", resource_id="fs:repo-main")


def _manager(tmp_path) -> WorldStorageManager:
    return WorldStorageManager.open_or_init(
        tmp_path / ".vcscore",
        world_store_id="store_world_test",
        stores=(SubstrateStoreSpec(identity=_workspace_identity(), locator="substrates/workspace.git"),),
    )


def _operation_final(
    operation_id: str,
    selected: dict[str, str],
    *,
    outcomes: list[dict[str, object]] | None = None,
    candidate_commits=None,
) -> dict[str, object]:
    return operation_final_with_head_selections(
        operation_id,
        selected,
        outcomes=outcomes,
        candidate_commits=candidate_commits,
    )


def _prepared_workspace_candidate(manager: WorldStorageManager, operation_id: str, parent: str):
    return create_prepared_candidate(
        manager.store("store_workspace"),
        operation_id=operation_id,
        binding="workspace",
        payload={"label": "workspace W43"},
        parents=(parent,),
        world_store=manager.world_store,
    )


def _candidate_outcome(
    manager: WorldStorageManager,
    candidate_commit: CandidateCommitRecord,
    *,
    final_operation_id: str,
) -> dict[str, object]:
    return candidate_outcome_for_commit(
        manager.store("store_workspace"),
        candidate_commit,
        final_operation_id=final_operation_id,
        world_store=manager.world_store,
    )


def _transition(operation_id: str, *, parents: list[str] | None = None) -> dict[str, object]:
    resolved_parents = parents or []
    extra = {"input_world": resolved_parents[0]} if resolved_parents else {}
    return {
        "schema": WORLD_TRANSITION_SCHEMA,
        "operation_id": operation_id,
        "parent_worlds": resolved_parents,
        **extra,
    }


def _snapshot(*heads: SubstrateHead) -> WorldSnapshot:
    return WorldSnapshot(tuple(heads))


def _published_base_world(manager: WorldStorageManager) -> tuple[str, str]:
    workspace = _prepared_existing_revision(
        manager,
        "refs/heads/main",
        operation_id="op-base-workspace",
        payload={"label": "workspace W42"},
        semantic_op="bootstrap",
    )
    snapshot = _snapshot(
        manager.substrate_head("store_workspace", binding="workspace", head=workspace, role="shepherd.WorkspaceRef")
    )
    world_oid = manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition("op-base"),
        operation_final=_bootstrap_operation_final(manager, "op-base", workspace),
    )
    assert manager.publish_root_world(ref=DEFAULT_GROUND_REF, world_oid=world_oid)
    return world_oid, workspace


def _prepared_existing_revision(
    manager: WorldStorageManager,
    ref: str,
    *,
    operation_id: str,
    payload: dict[str, object],
    semantic_op: str,
    parents: tuple[str, ...] = (),
) -> str:
    return manager.create_prepared_json_revision(
        "store_workspace",
        ref,
        operation_id=operation_id,
        binding="workspace",
        payload=payload,
        parents=parents,
        semantic_op=semantic_op,
    )


def _bootstrap_operation_final(manager: WorldStorageManager, operation_id: str, workspace: str) -> dict[str, object]:
    return attach_selection_evidence_ref(
        operation_final_with_head_selections(
            operation_id,
            {"workspace": workspace},
            selection_kinds={"workspace": "bootstrap"},
        ),
        binding="workspace",
        evidence_ref=selection_evidence_ref(
            manager.world_store,
            operation_id=operation_id,
            binding="workspace",
            store=manager.store("store_workspace"),
            head=workspace,
            evidence_kind="bootstrap",
        ),
    )


def _world_for_operation(
    manager: WorldStorageManager,
    operation_id: str,
    workspace: str,
    *,
    parent_world: str | None = None,
) -> str:
    snapshot = _snapshot(
        manager.substrate_head("store_workspace", binding="workspace", head=workspace, role="shepherd.WorkspaceRef")
    )
    parents = () if parent_world is None else (parent_world,)
    operation_final = _operation_final(operation_id, {"workspace": workspace})
    if parent_world is None:
        operation_final = _bootstrap_operation_final(manager, operation_id, workspace)
    if parent_world is not None:
        parent_head = manager.read_world(parent_world).snapshot.head_for("workspace").head
        if parent_head != workspace:
            operation_final = attach_selection_evidence_ref(
                operation_final_with_head_selections(
                    operation_id,
                    {"workspace": workspace},
                    selection_kinds={"workspace": "import"},
                ),
                binding="workspace",
                evidence_ref=selection_evidence_ref(
                    manager.world_store,
                    operation_id=operation_id,
                    binding="workspace",
                    store=manager.store("store_workspace"),
                    head=workspace,
                    evidence_kind="import",
                ),
            )
    return manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition(operation_id, parents=list(parents)),
        operation_final=operation_final,
        parents=parents,
    )


def _journal_replay_payload(manager: WorldStorageManager, world_oid: str) -> dict[str, object]:
    world = manager.read_world(world_oid)
    final = OperationFinalRecord(dict(world.operation_final))
    return {
        "snapshot": world.snapshot.to_json(),
        "snapshot_digest": world.snapshot.digest(),
        "transition": dict(world.transition),
        "parents": list(world.parent_oids),
        "operation_final": final.payload,
        "operation_final_digest": final.digest(),
        "candidate_commits": list(final.payload["candidate_commits"]),
    }


def _publication_plan_payload(
    manager: WorldStorageManager,
    world_oid: str,
    *,
    input_world_oid: str | None,
) -> dict[str, object]:
    if input_world_oid is None:
        plan = manager.build_root_publication_plan(ref=DEFAULT_GROUND_REF, world_oid=world_oid)
    else:
        plan = manager.build_advance_publication_plan(
            ref=DEFAULT_GROUND_REF,
            world_oid=world_oid,
            expected_oid=input_world_oid,
            input_world_oid=input_world_oid,
        )
    return {"publication_plan": plan.to_json(), "publication_plan_digest": plan.digest()}


def _record_publishing(
    manager: WorldStorageManager,
    operation_id: str,
    *,
    world_oid: str,
    input_world_oid: str,
) -> None:
    plan = manager.build_advance_publication_plan(
        ref=DEFAULT_GROUND_REF,
        world_oid=world_oid,
        expected_oid=input_world_oid,
        input_world_oid=input_world_oid,
    )
    manager.record_operation_publishing(operation_id, world_oid=world_oid, publication_plan=plan)


def _record_finalized_world(
    manager: WorldStorageManager,
    operation_id: str,
    world_oid: str,
    *,
    input_world_oid: str,
    candidate_refs=(),
    operation_kind: str = "shepherd.task",
    target_ref: str = DEFAULT_GROUND_REF,
) -> None:
    manager.record_operation_finalized(operation_id)


def _record_prepared_world(
    manager: WorldStorageManager,
    operation_id: str,
    world_oid: str,
    *,
    input_world_oid: str,
    candidate_refs=(),
    operation_kind: str = "shepherd.task",
    target_ref: str = DEFAULT_GROUND_REF,
) -> None:
    world = manager.read_world(world_oid)
    final = OperationFinalRecord(dict(world.operation_final))
    candidate_tuples = [_candidate_tuple(manager, candidate) for candidate in candidate_refs]
    prepared = PreparedWorldOperation(
        operation_id=operation_id,
        operation_kind=operation_kind,
        target_ref=target_ref,
        input_world_oid=input_world_oid,
        snapshot=world.snapshot,
        transition=dict(world.transition),
        candidate_tuples=tuple(candidate_tuples),
        candidate_refs=tuple(candidate_refs),
        candidate_commits=tuple(
            CandidateCommitRecord.from_json(dict(item)) for item in final.payload["candidate_commits"]
        ),
        candidate_outcomes=tuple(
            CandidateOutcomeRecord.from_operation_final_json(dict(item)) for item in final.payload["candidate_outcomes"]
        ),
        head_selections=tuple(dict(item) for item in final.payload["head_selections"]),
        selection_evidence=tuple(dict(item) for item in final.payload["selection_evidence"]),
        selected=dict(final.payload["selected"]),
        parents=world.parent_oids,
    )
    manager.record_operation_prepared(operation_id, prepared=prepared)


def _candidate_tuple(manager: WorldStorageManager, candidate) -> PreparedCandidateTupleRecord:
    store = manager.store(candidate.store_id)
    provenance = store.validate_prepared_candidate(
        candidate.head,
        evidence_resolver=manager.world_store.resolve_evidence_ref,
    )
    return PreparedCandidateTupleRecord(
        candidate=candidate,
        transition=provenance.transition,
        plan=provenance.plan,
        preparation=provenance.preparation,
        candidate_commit=store.candidate_commit_record(
            candidate,
            evidence_resolver=manager.world_store.resolve_evidence_ref,
        ),
    )


def test_world_operation_journal_round_trips_closed_chain_after_reopen(tmp_path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    manager.open_operation_journal(
        operation_id="op-loop",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    candidate, candidate_commit = _prepared_workspace_candidate(manager, "op-loop", workspace)
    selected = {"workspace": candidate.head}
    outcomes = (_candidate_outcome(manager, candidate_commit, final_operation_id="op-loop"),)
    p1_snapshot = _snapshot(
        manager.substrate_head(
            "store_workspace", binding="workspace", head=candidate.head, role="shepherd.WorkspaceRef"
        )
    )
    p1 = manager.create_unsafe_world(
        snapshot=p1_snapshot,
        transition=_transition("op-loop", parents=[p0]),
        operation_final=_operation_final(
            "op-loop", selected, outcomes=[dict(outcomes[0])], candidate_commits=[candidate_commit]
        ),
        parents=(p0,),
    )
    _record_prepared_world(manager, "op-loop", p1, input_world_oid=p0, candidate_refs=(candidate,))
    _record_finalized_world(manager, "op-loop", p1, input_world_oid=p0, candidate_refs=(candidate,))
    manager.record_operation_world_committed("op-loop", world_oid=p1)
    _record_publishing(manager, "op-loop", world_oid=p1, input_world_oid=p0)
    assert manager.advance_world_ref(ref=DEFAULT_GROUND_REF, world_oid=p1, input_world_oid=p0)
    manager.record_operation_published("op-loop", world_oid=p1)
    manager.close_operation_journal("op-loop", world_oid=p1)

    reopened = _manager(tmp_path)
    history = reopened.read_operation_journal("op-loop", family="closed")

    assert [entry.payload["status"] for entry in history.entries] == [
        "opened",
        "prepared",
        "finalized",
        "world_committed",
        "publishing",
        "published",
        "closed",
    ]
    assert history.tip.payload["world_oid"] == p1
    assert operation_journal_ref("open", "op-loop") not in reopened.world_store.repo.references
    assert reopened.fsck_operation_journal("op-loop", family="closed").ok

    # A prior successful read must not excuse reading and validating the same OID again.
    # Simulate a corrupt storage read without changing the ref or its commit identity.
    read_blob = journal_module._read_blob_bytes

    def corrupt_read(repo, tree, path):
        raw = read_blob(repo, tree, path)
        if path == journal_module.OPERATION_JOURNAL_PATH:
            payload = journal_module.load_canonical_json(raw)
            if "prepared_world_operation" in payload:
                payload["prepared_world_operation_digest"] = "sha256:" + "0" * 64
                return canonical_bytes(payload)
        return raw

    monkeypatch.setattr(journal_module, "_read_blob_bytes", corrupt_read)
    with pytest.raises(InvalidRepositoryStateError, match="prepared_world_operation_digest disagrees"):
        reopened.read_operation_journal("op-loop", family="closed")


def test_world_operation_journal_world_committed_derives_final_evidence_from_world(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    operation_id = "op-derive-final"
    candidate, candidate_commit = _prepared_workspace_candidate(manager, operation_id, workspace)
    snapshot = _snapshot(
        manager.substrate_head(
            "store_workspace", binding="workspace", head=candidate.head, role="shepherd.WorkspaceRef"
        )
    )
    outcome = candidate_outcome_for_commit(
        manager.store("store_workspace"),
        candidate_commit,
        final_operation_id=operation_id,
        world_store=manager.world_store,
    )
    world_oid = manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition(operation_id, parents=[p0]),
        operation_final=_operation_final(
            operation_id,
            {"workspace": candidate.head},
            outcomes=[outcome],
            candidate_commits=[candidate_commit],
        ),
        parents=(p0,),
    )
    manager.open_operation_journal(
        operation_id=operation_id,
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, operation_id, world_oid, input_world_oid=p0, candidate_refs=(candidate,))
    _record_finalized_world(manager, operation_id, world_oid, input_world_oid=p0, candidate_refs=(candidate,))
    manager.record_operation_world_committed(operation_id, world_oid=world_oid)

    tip = manager.read_operation_journal(operation_id).tip.payload
    assert tip["selected"] == {"workspace": candidate.head}
    assert tip["candidate_outcomes"] == [outcome]
    assert tip["operation_final_digest"] == manager.read_world(world_oid).transition["operation_final"]["digest"]


def _refuse_next_journal_write(monkeypatch) -> None:
    """Refuse before writing; late errors have separate partial-write controls."""
    monkeypatch.setattr(
        "vcs_core._world_operation_journal.run_update_ref_stdin",
        lambda _repo, _moves: UpdateRefStdinResult(ok=False, detail="simulated journal refusal"),
    )


def test_world_operation_journal_close_refusal_preserves_open(tmp_path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-close-fail", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-close-fail",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-close-fail", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-close-fail", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-close-fail", world_oid=world_oid)
    _record_publishing(manager, "op-close-fail", world_oid=world_oid, input_world_oid=p0)
    manager.record_operation_published("op-close-fail", world_oid=world_oid)
    open_ref = operation_journal_ref("open", "op-close-fail")

    _refuse_next_journal_write(monkeypatch)
    with pytest.raises(InvalidRepositoryStateError):
        manager.close_operation_journal("op-close-fail", world_oid=world_oid)

    # Refusal before writing preserves the open journal.
    assert manager.read_operation_journal("op-close-fail").tip.payload["status"] == "published"
    with pytest.raises(InvalidRepositoryStateError, match="ref is missing"):
        manager.read_operation_journal("op-close-fail", family="closed")


def test_world_operation_journal_close_publishes_terminal_and_deletes_open(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-close-ok", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-close-ok",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-close-ok", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-close-ok", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-close-ok", world_oid=world_oid)
    _record_publishing(manager, "op-close-ok", world_oid=world_oid, input_world_oid=p0)
    manager.record_operation_published("op-close-ok", world_oid=world_oid)

    manager.close_operation_journal("op-close-ok", world_oid=world_oid)

    # Successful completion leaves only the terminal ref.
    assert manager.read_operation_journal("op-close-ok", family="closed").tip.payload["status"] == "closed"
    assert operation_journal_ref("open", "op-close-ok") not in manager.world_store.repo.references


def test_world_operation_journal_cleanup_accepts_legacy_open_ref_at_terminal_tip(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-legacy-open-terminal", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-legacy-open-terminal",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-legacy-open-terminal", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-legacy-open-terminal", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-legacy-open-terminal", world_oid=world_oid)
    _record_publishing(manager, "op-legacy-open-terminal", world_oid=world_oid, input_world_oid=p0)
    manager.record_operation_published("op-legacy-open-terminal", world_oid=world_oid)
    manager.close_operation_journal("op-legacy-open-terminal", world_oid=world_oid)
    closed_tip = manager.read_operation_journal("op-legacy-open-terminal", family="closed").tip.oid
    open_ref = operation_journal_ref("open", "op-legacy-open-terminal")
    manager.world_store.repo.references.create(open_ref, pygit2.Oid(hex=closed_tip))

    assert manager.cleanup_stale_terminal_operation_open_ref(
        "op-legacy-open-terminal",
        terminal_family="closed",
    )

    assert open_ref not in manager.world_store.repo.references


def test_world_operation_journal_cleanup_transaction_failure_keeps_open_ref(tmp_path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-cleanup-fail", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-cleanup-fail",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-cleanup-fail", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-cleanup-fail", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-cleanup-fail", world_oid=world_oid)
    _record_publishing(manager, "op-cleanup-fail", world_oid=world_oid, input_world_oid=p0)
    manager.record_operation_published("op-cleanup-fail", world_oid=world_oid)
    manager.close_operation_journal("op-cleanup-fail", world_oid=world_oid)
    closed_tip = manager.read_operation_journal("op-cleanup-fail", family="closed").tip.oid
    open_ref = operation_journal_ref("open", "op-cleanup-fail")
    manager.world_store.repo.references.create(open_ref, pygit2.Oid(hex=closed_tip))

    _refuse_next_journal_write(monkeypatch)
    with pytest.raises(InvalidRepositoryStateError):
        manager.cleanup_stale_terminal_operation_open_ref("op-cleanup-fail", terminal_family="closed")

    # Refusal before writing preserves the stale open ref.
    assert open_ref in manager.world_store.repo.references


def test_world_operation_journal_open_surfaces_authority_conflict_without_retry(tmp_path, monkeypatch) -> None:
    """The negative case: an AUTHORITY-ref precondition failure (a same-operation race created the
    open ref) is a real conflict -- surfaced immediately, never retried as index contention."""
    import vcs_core._world_operation_journal as journal_mod

    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    open_ref = operation_journal_ref("open", "op-conflict")
    real_run = journal_mod.run_update_ref_stdin
    state = {"n": 0}

    def injected(repo, moves):
        state["n"] += 1
        if state["n"] == 1:
            # A concurrent process created the SAME open ref: the create-only authority precondition
            # now fails. This is a conflict, not index contention -> must surface, not retry.
            repo.references.create(open_ref, pygit2.Oid(hex=p0))
            return real_run(repo, moves)
        return real_run(repo, moves)

    monkeypatch.setattr(journal_mod, "run_update_ref_stdin", injected)
    with pytest.raises(InvalidRepositoryStateError, match="ref transaction failed"):
        manager.open_operation_journal(
            operation_id="op-conflict",
            operation_kind="shepherd.task",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=p0,
        )

    assert state["n"] == 1  # surfaced immediately, NOT retried


def test_world_operation_journal_archive_refusal_preserves_open(tmp_path, monkeypatch) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    manager.open_operation_journal(
        operation_id="op-archive-fail",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    manager.fail_operation_journal("op-archive-fail", error="boom")
    open_ref = operation_journal_ref("open", "op-archive-fail")

    _refuse_next_journal_write(monkeypatch)
    with pytest.raises(InvalidRepositoryStateError):
        manager.archive_operation_journal("op-archive-fail")

    # Refusal before writing preserves the failed open journal.
    assert manager.read_operation_journal("op-archive-fail").tip.payload["status"] == "failed"
    with pytest.raises(InvalidRepositoryStateError, match="ref is missing"):
        manager.read_operation_journal("op-archive-fail", family="archived")


def test_world_operation_journal_rejects_operation_id_reuse_across_families(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    manager.open_operation_journal(
        operation_id="op-reused-open",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )

    with pytest.raises(InvalidRepositoryStateError, match="already exists"):
        manager.open_operation_journal(
            operation_id="op-reused-open",
            operation_kind="shepherd.task",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=p0,
        )

    manager.open_operation_journal(
        operation_id="op-reused-archived",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    manager.fail_operation_journal("op-reused-archived", error="boom")
    manager.archive_operation_journal("op-reused-archived")

    with pytest.raises(InvalidRepositoryStateError, match="already exists"):
        manager.open_operation_journal(
            operation_id="op-reused-archived",
            operation_kind="shepherd.task",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=p0,
        )


def test_world_operation_journal_rejects_invalid_lifecycle_transition(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-invalid", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-invalid",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )

    with pytest.raises(InvalidRepositoryStateError, match="invalid operation journal transition"):
        manager.close_operation_journal("op-invalid", world_oid=world_oid)


def test_world_operation_journal_requires_finalized_before_world_committed(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-unfinalized", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-unfinalized",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-unfinalized", world_oid, input_world_oid=p0)

    with pytest.raises(InvalidRepositoryStateError, match="prepared -> world_committed"):
        manager.record_operation_world_committed("op-unfinalized", world_oid=world_oid)


def test_world_operation_journal_requires_publishing_before_published(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-unpublished-intent", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-unpublished-intent",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-unpublished-intent", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-unpublished-intent", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-unpublished-intent", world_oid=world_oid)

    with pytest.raises(InvalidRepositoryStateError, match="world_committed -> published"):
        manager.record_operation_published("op-unpublished-intent", world_oid=world_oid)


def test_world_operation_journal_rejects_world_oid_change_after_committed(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-world-oid-change", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-world-oid-change",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-world-oid-change", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-world-oid-change", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-world-oid-change", world_oid=world_oid)
    _record_publishing(manager, "op-world-oid-change", world_oid=world_oid, input_world_oid=p0)
    other_workspace = _prepared_existing_revision(
        manager,
        "refs/heads/other",
        operation_id="op-world-oid-change-import",
        payload={"label": "other"},
        semantic_op="import",
    )
    other_world_oid = _world_for_operation(manager, "op-world-oid-change", other_workspace, parent_world=p0)

    with pytest.raises(InvalidRepositoryStateError, match="world_oid cannot change"):
        manager.record_operation_published("op-world-oid-change", world_oid=other_world_oid)

    tip = manager.read_operation_journal("op-world-oid-change").tip.payload
    assert tip["status"] == "publishing"
    assert tip["world_oid"] == world_oid


def test_world_operation_journal_rejects_world_oid_change_after_published(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-final-digest-change", workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id="op-final-digest-change",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, "op-final-digest-change", world_oid, input_world_oid=p0)
    _record_finalized_world(manager, "op-final-digest-change", world_oid, input_world_oid=p0)
    manager.record_operation_world_committed("op-final-digest-change", world_oid=world_oid)
    _record_publishing(manager, "op-final-digest-change", world_oid=world_oid, input_world_oid=p0)
    manager.record_operation_published("op-final-digest-change", world_oid=world_oid)
    other_workspace = _prepared_existing_revision(
        manager,
        "refs/heads/other",
        operation_id="op-final-digest-change-import",
        payload={"label": "other"},
        semantic_op="import",
    )
    other_world_oid = _world_for_operation(manager, "op-final-digest-change", other_workspace, parent_world=p0)

    with pytest.raises(InvalidRepositoryStateError, match="world_oid cannot change"):
        manager.close_operation_journal("op-final-digest-change", world_oid=other_world_oid)

    tip = manager.read_operation_journal("op-final-digest-change").tip.payload
    assert tip["status"] == "published"
    assert tip["operation_final_digest"] == manager.read_world(world_oid).transition["operation_final"]["digest"]


def test_world_operation_journal_fsck_reports_missing_candidate_ref(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    manager.open_operation_journal(
        operation_id="op-missing-candidate",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    candidate, candidate_commit = create_prepared_candidate(
        manager.store("store_workspace"),
        operation_id="op-missing-candidate",
        binding="workspace",
        payload={"label": "workspace W43"},
        parents=(workspace,),
        world_store=manager.world_store,
    )
    snapshot = _snapshot(
        manager.substrate_head(
            "store_workspace", binding="workspace", head=candidate.head, role="shepherd.WorkspaceRef"
        )
    )
    world_oid = manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition("op-missing-candidate", parents=[p0]),
        operation_final=_operation_final(
            "op-missing-candidate",
            {"workspace": candidate.head},
            outcomes=[_candidate_outcome(manager, candidate_commit, final_operation_id="op-missing-candidate")],
            candidate_commits=[candidate_commit],
        ),
        parents=(p0,),
    )
    _record_prepared_world(manager, "op-missing-candidate", world_oid, input_world_oid=p0, candidate_refs=(candidate,))
    manager.store("store_workspace").repo.references[candidate.ref].delete()

    report = manager.fsck_operation_journal("op-missing-candidate")

    assert not report.ok
    assert report.issues == (f"operation journal candidate ref is missing: {candidate.ref}",)


def test_world_operation_journal_archived_ref_survives_after_open_ref_delete(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    manager.open_operation_journal(
        operation_id="op-archive",
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    manager.fail_operation_journal("op-archive", error="child failed")
    manager.archive_operation_journal("op-archive")

    history = manager.read_operation_journal("op-archive", family="archived")

    assert [entry.payload["status"] for entry in history.entries] == ["opened", "failed", "archived"]
    assert history.tip.payload["error"] == "child failed"
    assert operation_journal_ref("open", "op-archive") not in manager.world_store.repo.references


def test_world_operation_journal_fsck_rejects_noncanonical_journal_record(tmp_path) -> None:
    manager = _manager(tmp_path)
    _write_manual_journal_commit(
        manager,
        operation_id="op-corrupt",
        payload_bytes=b'{"schema":"vcscore/operation-journal/v1"}',
        ref=operation_journal_ref("open", "op-corrupt"),
    )

    report = manager.fsck_operation_journal("op-corrupt")

    assert not report.ok
    assert "canonical record is missing the vcs-core v2 domain prefix" in report.issues[0]


@pytest.mark.parametrize(
    ("status", "payload_extra", "expected"),
    [
        ("world_committed", {"world_oid": "1" * 40}, "operation_final_digest"),
        (
            "publishing",
            {"world_oid": "1" * 40, "operation_final_digest": "sha256:" + "0" * 64},
            "publication_plan",
        ),
        ("published", {"operation_final_digest": "sha256:" + "0" * 64}, "world_oid"),
        ("published", {"world_oid": "1" * 40, "operation_final_digest": "sha256:" + "0" * 64}, "publication_plan"),
        ("closed", {"world_oid": "1" * 40}, "operation_final_digest"),
        ("closed", {"world_oid": "1" * 40, "operation_final_digest": "sha256:" + "0" * 64}, "publication_plan"),
        ("failed", {}, "error"),
        ("archived", {}, "error"),
    ],
)
def test_world_operation_journal_fsck_requires_status_specific_fields(
    tmp_path,
    status: str,
    payload_extra: dict[str, object],
    expected: str,
) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": f"op-missing-{expected}-{status}",
        "operation_kind": "shepherd.task",
        "status": status,
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": p0,
        "candidate_refs": [],
        "candidate_outcomes": [],
        "selected": {},
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
        **payload_extra,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=str(payload["operation_id"]),
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", str(payload["operation_id"])),
    )

    report = manager.fsck_operation_journal(str(payload["operation_id"]))

    assert not report.ok
    assert expected in report.issues[0]


def test_world_operation_journal_fsck_rejects_self_digested_malformed_publication_plan(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    operation_id = "op-malformed-publication-plan"
    raw_plan = {
        "schema": "vcscore/world-publication-plan/v1",
        "authority_ref": DEFAULT_GROUND_REF,
        "world_store_id": manager.world_store.world_store_id,
        "world_oid": p0,
        "expected_oid": None,
        "input_world_oid": None,
    }
    plan_digest = canonical_digest(raw_plan)
    plan = {**raw_plan, "publication_plan_digest": plan_digest}
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": operation_id,
        "operation_kind": "shepherd.task",
        "status": "publishing",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": None,
        "world_oid": p0,
        "operation_final_digest": "sha256:" + "0" * 64,
        "candidate_refs": [],
        "candidate_outcomes": [],
        "selected": {},
        "publication_plan": plan,
        "publication_plan_digest": plan_digest,
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", operation_id),
    )

    report = manager.fsck_operation_journal(operation_id)

    assert not report.ok
    assert "missing publication plan fields" in report.issues[0]


def test_world_operation_journal_fsck_rejects_tampered_finalized_replay_payload(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    operation_id = "op-bad-finalized-replay"
    world_oid = _world_for_operation(manager, operation_id, workspace, parent_world=p0)
    world = manager.read_world(world_oid)
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": operation_id,
        "operation_kind": "shepherd.task",
        "status": "finalized",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": p0,
        "candidate_refs": [],
        "candidate_outcomes": list(world.operation_final["candidate_outcomes"]),
        "selected": dict(world.operation_final["selected"]),
        **_journal_replay_payload(manager, world_oid),
        "snapshot_digest": "sha256:" + "0" * 64,
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", operation_id),
    )

    report = manager.fsck_operation_journal(operation_id)

    assert not report.ok
    assert "snapshot_digest disagrees with snapshot" in report.issues[0]


def test_world_operation_journal_fsck_rejects_selected_drift_from_world_evidence(tmp_path) -> None:
    manager = _manager(tmp_path)
    _p0, workspace = _published_base_world(manager)
    operation_id = "op-selected-drift"
    world_oid = _world_for_operation(manager, operation_id, workspace)
    digest = str(manager.read_world(world_oid).transition["operation_final"]["digest"])
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": operation_id,
        "operation_kind": "shepherd.task",
        "status": "closed",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": world_oid,
        "world_oid": world_oid,
        "operation_final_digest": digest,
        "candidate_refs": [],
        "candidate_outcomes": [],
        **_journal_replay_payload(manager, world_oid),
        **_publication_plan_payload(manager, world_oid, input_world_oid=None),
        "selected": {"workspace": "0" * 40},
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("closed", operation_id),
    )

    report = manager.fsck_operation_journal(operation_id, family="closed")

    assert not report.ok
    assert "selected heads disagree with operation_final" in report.issues[0]


def test_world_operation_journal_fsck_rejects_candidate_outcome_drift_from_world_evidence(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    operation_id = "op-outcome-drift"
    candidate, candidate_commit = _prepared_workspace_candidate(manager, operation_id, workspace)
    snapshot = _snapshot(
        manager.substrate_head(
            "store_workspace", binding="workspace", head=candidate.head, role="shepherd.WorkspaceRef"
        )
    )
    outcome = {"binding": "workspace", "candidate": candidate.head, "outcome": "selected"}
    world_oid = manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition(operation_id, parents=[p0]),
        operation_final=_operation_final(
            operation_id,
            {"workspace": candidate.head},
            outcomes=[outcome],
            candidate_commits=[candidate_commit],
        ),
        parents=(p0,),
    )
    digest = str(manager.read_world(world_oid).transition["operation_final"]["digest"])
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": operation_id,
        "operation_kind": "shepherd.task",
        "status": "closed",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": p0,
        "world_oid": world_oid,
        "operation_final_digest": digest,
        "candidate_refs": [],
        "selected": {"workspace": candidate.head},
        **_journal_replay_payload(manager, world_oid),
        **_publication_plan_payload(manager, world_oid, input_world_oid=p0),
        "candidate_outcomes": [],
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("closed", operation_id),
    )

    report = manager.fsck_operation_journal(operation_id, family="closed")

    assert not report.ok
    assert "candidate_outcomes disagree with operation_final" in report.issues[0]


def test_world_operation_journal_fsck_rejects_operation_id_drift_from_world_evidence(tmp_path) -> None:
    manager = _manager(tmp_path)
    _p0, workspace = _published_base_world(manager)
    world_oid = _world_for_operation(manager, "op-world", workspace)
    digest = str(manager.read_world(world_oid).transition["operation_final"]["digest"])
    payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": "op-journal",
        "operation_kind": "shepherd.task",
        "status": "closed",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": world_oid,
        "world_oid": world_oid,
        "operation_final_digest": digest,
        "candidate_refs": [],
        "candidate_outcomes": [],
        "selected": {"workspace": workspace},
        **_journal_replay_payload(manager, world_oid),
        **_publication_plan_payload(manager, world_oid, input_world_oid=None),
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id="op-journal",
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("closed", "op-journal"),
    )

    report = manager.fsck_operation_journal("op-journal", family="closed")

    assert not report.ok
    assert "operation id disagrees with operation-final" in report.issues[0]


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("world_oid", "2" * 40),
        ("operation_final_digest", "sha256:" + "1" * 64),
        ("selected", {"workspace": "0" * 40}),
        ("candidate_outcomes", [{"binding": "workspace", "candidate": "0" * 40, "outcome": "selected"}]),
    ],
)
def test_world_operation_journal_fsck_rejects_monotonic_field_changes(
    tmp_path,
    field: str,
    replacement: object,
) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    operation_id = f"op-mutated-{field}"
    world_oid = _world_for_operation(manager, operation_id, workspace, parent_world=p0)
    manager.open_operation_journal(
        operation_id=operation_id,
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, operation_id, world_oid, input_world_oid=p0)
    _record_finalized_world(manager, operation_id, world_oid, input_world_oid=p0)
    manager.record_operation_world_committed(operation_id, world_oid=world_oid)
    prior = manager.read_operation_journal(operation_id).tip
    payload = {
        **prior.payload,
        **_publication_plan_payload(manager, world_oid, input_world_oid=p0),
        field: replacement,
        "status": "publishing",
        "seq": int(prior.payload["seq"]) + 1,
        "previous_journal_oid": prior.oid,
        "updated_at_unix_ns": int(prior.payload["updated_at_unix_ns"]) + 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", operation_id),
        parents=(prior.oid,),
    )

    report = manager.fsck_operation_journal(operation_id)

    assert not report.ok
    assert f"{field} cannot change" in report.issues[0] or field in report.issues[0]


def test_world_operation_journal_fsck_rejects_candidate_ref_drift_after_finalization(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, workspace = _published_base_world(manager)
    operation_id = "op-mutated-candidate-refs"
    candidate, candidate_commit = _prepared_workspace_candidate(manager, operation_id, workspace)
    snapshot = _snapshot(
        manager.substrate_head(
            "store_workspace", binding="workspace", head=candidate.head, role="shepherd.WorkspaceRef"
        )
    )
    world_oid = manager.create_unsafe_world(
        snapshot=snapshot,
        transition=_transition(operation_id, parents=[p0]),
        operation_final=_operation_final(
            operation_id,
            {"workspace": candidate.head},
            outcomes=[_candidate_outcome(manager, candidate_commit, final_operation_id=operation_id)],
            candidate_commits=[candidate_commit],
        ),
        parents=(p0,),
    )
    manager.open_operation_journal(
        operation_id=operation_id,
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=p0,
    )
    _record_prepared_world(manager, operation_id, world_oid, input_world_oid=p0, candidate_refs=(candidate,))
    _record_finalized_world(manager, operation_id, world_oid, input_world_oid=p0, candidate_refs=(candidate,))
    prior = manager.read_operation_journal(operation_id).tip
    payload = {
        **prior.payload,
        "candidate_refs": [],
        "world_oid": world_oid,
        "status": "world_committed",
        "seq": int(prior.payload["seq"]) + 1,
        "previous_journal_oid": prior.oid,
        "updated_at_unix_ns": int(prior.payload["updated_at_unix_ns"]) + 1,
    }
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", operation_id),
        parents=(prior.oid, world_oid),
    )

    report = manager.fsck_operation_journal(operation_id)

    assert not report.ok
    assert "candidate_refs cannot change after finalization" in report.issues[0]


@pytest.mark.parametrize("damage", ["missing", "wrong", "reversed", "extra"])
def test_world_committed_requires_exact_custody_and_journal_parents(tmp_path, damage) -> None:
    manager = _manager(tmp_path)
    base, workspace = _published_base_world(manager)
    operation_id = "op-world-custody"
    world = _world_for_operation(manager, operation_id, workspace, parent_world=base)
    manager.open_operation_journal(
        operation_id=operation_id,
        operation_kind="shepherd.task",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=base,
    )
    _record_prepared_world(manager, operation_id, world, input_world_oid=base)
    _record_finalized_world(manager, operation_id, world, input_world_oid=base)
    previous = manager.read_operation_journal(operation_id).tip.oid
    entry = manager.record_operation_world_committed(operation_id, world_oid=world)
    assert manager.read_operation_journal(operation_id).tip.parent_oid == previous
    assert tuple(map(str, manager.world_store.repo[entry.oid].parent_ids)) == (previous, world)
    _write_manual_journal_commit(
        manager,
        operation_id=operation_id,
        payload_bytes=canonical_bytes(entry.payload),
        ref=operation_journal_ref("open", operation_id),
        parents={
            "missing": (previous,),
            "wrong": (previous, base),
            "reversed": (world, previous),
            "extra": (previous, world, base),
        }[damage],
    )
    message = "previous_journal_oid disagrees" if damage == "reversed" else "custody mismatch"
    with pytest.raises(InvalidRepositoryStateError, match=message):
        manager.read_operation_journal(operation_id)


def test_world_operation_journal_fsck_rejects_broken_parent_chain(tmp_path) -> None:
    manager = _manager(tmp_path)
    p0, _workspace = _published_base_world(manager)
    root_payload = {
        "schema": OPERATION_JOURNAL_SCHEMA,
        "operation_id": "op-broken",
        "operation_kind": "shepherd.task",
        "status": "opened",
        "seq": 0,
        "target_ref": DEFAULT_GROUND_REF,
        "input_world_oid": p0,
        "candidate_refs": [],
        "candidate_outcomes": [],
        "selected": {},
        "created_at_unix_ns": 1,
        "updated_at_unix_ns": 1,
    }
    root_oid = _write_manual_journal_commit(
        manager,
        operation_id="op-broken",
        payload_bytes=canonical_bytes(root_payload),
        ref=None,
    )
    child_payload = {
        **root_payload,
        "status": "prepared",
        "seq": 1,
        "previous_journal_oid": root_oid,
        "updated_at_unix_ns": 2,
    }
    _write_manual_journal_commit(
        manager,
        operation_id="op-broken",
        payload_bytes=canonical_bytes(child_payload),
        ref=operation_journal_ref("open", "op-broken"),
        parents=(),
    )

    report = manager.fsck_operation_journal("op-broken")

    assert not report.ok
    assert "previous_journal_oid disagrees with Git parent" in report.issues[0]


def _write_manual_journal_commit(
    manager: WorldStorageManager,
    *,
    operation_id: str,
    payload_bytes: bytes,
    ref: str | None,
    parents: tuple[str, ...] = (),
    request_blob: str | None = None,
) -> str:
    repo = manager.world_store.repo
    meta_builder = repo.TreeBuilder()
    if request_blob is not None:
        insert_tree_entry(
            repo, meta_builder, "operation-request.bin", pygit2.Oid(hex=request_blob), pygit2.GIT_FILEMODE_BLOB
        )
    insert_tree_entry(
        repo,
        meta_builder,
        OPERATION_JOURNAL_PATH.split("/")[-1],
        repo.create_blob(payload_bytes),
        pygit2.GIT_FILEMODE_BLOB,
    )
    root_builder = repo.TreeBuilder()
    insert_tree_entry(repo, root_builder, "meta", meta_builder.write(), pygit2.GIT_FILEMODE_TREE)
    signature = pygit2.Signature("vcs-core operation journal", "vcs-core@example.invalid")
    oid = create_commit_with_recovery(
        repo,
        None,
        signature,
        signature,
        f"manual journal {operation_id}",
        root_builder.write(),
        [pygit2.Oid(hex=parent) for parent in parents],
    )
    if ref is not None:
        repo.references.create(ref, oid, force=True)
    return str(oid)


@pytest.mark.parametrize("input_bytes", [b"", b"\xff\x00", b'{"mutates":false}', b'{"mutates":0}'])
def test_request_bytes_survive_reopen_and_archive_before_candidates(tmp_path, input_bytes) -> None:
    """Opaque input custody preserves exact bytes without interpreting dialect declarations."""
    manager = _manager(tmp_path)
    before_refs = tuple(manager.store("store_workspace").repo.references)
    opened = manager.open_operation_journal(
        operation_id="request",
        operation_kind="registration",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=None,
        request_bytes=input_bytes,
    )
    assert opened.request_bytes == input_bytes
    assert opened.payload["candidate_refs"] == []
    assert tuple(manager.store("store_workspace").repo.references) == before_refs
    manager.fail_operation_journal("request", error="cancelled before preparation")
    manager.archive_operation_journal("request")
    history = _manager(tmp_path).read_operation_journal("request", family="archived")
    assert [entry.request_bytes for entry in history.entries] == [input_bytes] * 3
    assert len({entry.payload["request"]["blob"] for entry in history.entries}) == 1
    assert DEFAULT_GROUND_REF not in manager.world_store.repo.references


@pytest.mark.parametrize("input_bytes", [bytearray(b"mutable"), "text", b"x" * (MAX_OPERATION_REQUEST_BYTES + 1)])
def test_invalid_request_refuses_before_journal_claim(tmp_path, input_bytes) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="bounded immutable"):
        manager.open_operation_journal(
            operation_id="request",
            operation_kind="registration",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=None,
            request_bytes=input_bytes,
        )
    assert operation_journal_ref("open", "request") not in manager.world_store.repo.references


def test_maximum_request_is_retained_as_one_exact_blob(tmp_path) -> None:
    """Maximum input stays one stored blob and one immutable value per history read."""
    manager = _manager(tmp_path)
    data = b"x" * MAX_OPERATION_REQUEST_BYTES
    opened = manager.open_operation_journal(
        operation_id="maximum",
        operation_kind="registration",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=None,
        request_bytes=data,
    )
    assert opened.payload["request"]["size"] == MAX_OPERATION_REQUEST_BYTES
    manager.fail_operation_journal("maximum", error="cancelled before preparation")
    manager.archive_operation_journal("maximum")
    history = _manager(tmp_path).read_operation_journal("maximum", family="archived")
    assert history.tip.request_bytes == data
    assert len(history.entries) == 3
    assert all(entry.request_bytes is history.tip.request_bytes for entry in history.entries)


def test_causal_admission_identity_cannot_change_in_reopened_history(tmp_path) -> None:
    """Owner coordinates used by readiness admission remain fixed with the request."""
    manager = _manager(tmp_path)
    first = manager.open_operation_journal(
        operation_id="owned",
        operation_kind="registration",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=None,
        causal_links={"owner": "original"},
    )
    failed = manager.fail_operation_journal("owned", error="cancelled")
    payload = dict(failed.payload)
    payload["causal_links"] = {"owner": "replacement"}
    _write_manual_journal_commit(
        manager,
        operation_id="owned",
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", "owned"),
        parents=(first.oid,),
    )
    with pytest.raises(InvalidRepositoryStateError, match="causal links"):
        _manager(tmp_path).read_operation_journal("owned")


@pytest.mark.parametrize("fault", ["missing_tree_entry", "digest", "size", "changed_input"])
def test_readback_refuses_broken_request_custody_or_rebinding(tmp_path, fault) -> None:
    manager = _manager(tmp_path)
    first = manager.open_operation_journal(
        operation_id="request",
        operation_kind="registration",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=None,
        request_bytes=b"original",
    )
    failed = manager.fail_operation_journal("request", error="cancelled")
    payload = dict(failed.payload)
    descriptor = dict(payload["request"])
    request_blob = descriptor["blob"]
    if fault == "missing_tree_entry":
        request_blob = None
    elif fault == "digest":
        descriptor["digest"] = "sha256:" + "0" * 64
    elif fault == "size":
        descriptor["size"] = True
    else:
        other = manager.open_operation_journal(
            operation_id="other",
            operation_kind="registration",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=None,
            request_bytes=b"changed",
        )
        descriptor = other.payload["request"]
        request_blob = descriptor["blob"]
    payload["request"] = descriptor
    _write_manual_journal_commit(
        manager,
        operation_id="request",
        payload_bytes=canonical_bytes(payload),
        ref=operation_journal_ref("open", "request"),
        parents=(first.oid,),
        request_blob=request_blob,
    )
    with pytest.raises(InvalidRepositoryStateError, match="request"):
        _manager(tmp_path).read_operation_journal("request")


@pytest.mark.parametrize("applied", ["terminal", "both"])
def test_terminal_write_late_error_preserves_authority_for_restarted_recovery(tmp_path, monkeypatch, applied):
    """Commit real Git moves before a reported error; never infer rollback or retry."""
    import json
    import subprocess
    import sys

    import vcs_core._world_operation_journal as journal

    manager = _manager(tmp_path)
    base, _workspace = _published_base_world(manager)
    operation = "late-terminal"
    manager.open_operation_journal(
        operation_id=operation, operation_kind="test", target_ref=DEFAULT_GROUND_REF, input_world_oid=base
    )
    manager.fail_operation_journal(operation, error="preparation refused")
    prior = manager.read_operation_journal(operation).tip.oid
    real = journal.run_update_ref_stdin
    calls = []

    def late_error(repo, moves):
        calls.append(tuple(moves))
        assert real(repo, moves[:1] if applied == "terminal" else moves).ok
        return UpdateRefStdinResult(False, "reported failure after durable write")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "run_update_ref_stdin", late_error)
        with pytest.raises(InvalidRepositoryStateError, match="ref transaction failed"):
            manager.archive_operation_journal(operation)
    assert len(calls) == 1
    archived = manager.read_operation_journal(operation, family="archived").tip
    assert archived.parent_oid == prior
    assert manager.read_world(DEFAULT_GROUND_REF).oid == base
    observed = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json,sys
from vcs_core.testing import WorldStorageManager
from vcs_core._operation_journal_inventory import admission_operation_journal_items
from pathlib import Path
from vcs_core.testing import SubstrateStoreSpec
from vcs_core.spi import SubstrateStoreIdentity
m = WorldStorageManager.open_existing(Path(sys.argv[1])/".vcscore", world_store_id="store_world_test",
 stores=(SubstrateStoreSpec(identity=SubstrateStoreIdentity(store_id="store_workspace",kind="filesystem",resource_id="fs:repo-main"), locator="substrates/workspace.git"),))
print(json.dumps([x.fields['operation_id'] for x in admission_operation_journal_items(m)]))
""",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert json.loads(observed.stdout) == ([operation] if applied == "terminal" else [])
    assert manager.cleanup_stale_terminal_operation_open_ref(operation, terminal_family="archived") == (
        applied == "terminal"
    )
    assert not manager.cleanup_stale_terminal_operation_open_ref(operation, terminal_family="archived")
    assert manager.read_operation_journal(operation, family="archived").tip.oid == archived.oid
    assert manager.read_world(DEFAULT_GROUND_REF).oid == base


def test_open_late_error_leaves_discoverable_intent_without_retry(tmp_path, monkeypatch):
    import vcs_core._world_operation_journal as journal
    from vcs_core._operation_journal_inventory import admission_operation_journal_items

    manager = _manager(tmp_path)
    real = journal.run_update_ref_stdin
    calls = []

    def late_error(repo, moves):
        calls.append(tuple(moves))
        assert real(repo, moves).ok
        return UpdateRefStdinResult(False, "late response")

    monkeypatch.setattr(journal, "run_update_ref_stdin", late_error)
    with pytest.raises(InvalidRepositoryStateError):
        manager.open_operation_journal(
            operation_id="late-open", operation_kind="test", target_ref=DEFAULT_GROUND_REF, input_world_oid=None
        )
    assert len(calls) == 1
    assert [item.fields["operation_id"] for item in admission_operation_journal_items(manager)] == ["late-open"]


def test_terminal_ref_create_conflict_preserves_open_authority(tmp_path):
    manager = _manager(tmp_path)
    manager.open_operation_journal(
        operation_id="terminal-conflict", operation_kind="test", target_ref=DEFAULT_GROUND_REF, input_world_oid=None
    )
    manager.fail_operation_journal("terminal-conflict", error="failed")
    prior = manager.read_operation_journal("terminal-conflict").tip.oid
    terminal_ref = operation_journal_ref("archived", "terminal-conflict")
    manager.world_store.repo.references.create(terminal_ref, pygit2.Oid(hex=prior))
    with pytest.raises(InvalidRepositoryStateError, match="ref transaction failed"):
        manager.archive_operation_journal("terminal-conflict")
    assert manager.read_operation_journal("terminal-conflict").tip.oid == prior
    assert str(manager.world_store.repo.references[terminal_ref].target) == prior
