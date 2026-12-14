# under-test: vcs_core._publication_retention_controller
"""Protection establishment fails closed and preserves real candidate recovery content."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from vcs_core import InvalidRepositoryStateError, WorldSnapshot
from vcs_core.testing import DEFAULT_GROUND_REF

from .test_world_recovery import (
    _candidate_outcome,
    _manager,
    _operation_final,
    _prepared_workspace_candidate,
    _published_base,
    _transition,
)


def pending_publication(tmp_path):
    manager = _manager(tmp_path)
    workspace, base = _published_base(manager)
    candidate, commit = _prepared_workspace_candidate(manager, "protection", workspace)
    oid = manager.create_unsafe_world(
        snapshot=WorldSnapshot(
            (manager.substrate_head("store_workspace", binding="workspace", head=candidate.head, role="r"),)
        ),
        transition=_transition("protection", parents=[base]),
        operation_final=_operation_final(
            "protection",
            {"workspace": candidate.head},
            outcomes=[_candidate_outcome(manager, commit, final_operation_id="protection")],
            candidate_commits=[commit],
        ),
        parents=(base,),
    )
    plan = manager.build_advance_publication_plan(
        ref=DEFAULT_GROUND_REF,
        world_oid=oid,
        input_world_oid=base,
        expected_oid=base,
    )
    return manager, candidate, plan


def reopened_cleanup(root, oid):
    tests = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, sys
sys.path.insert(0, sys.argv[1])
from unit.test_world_recovery import _manager
from pathlib import Path
m = _manager(Path(sys.argv[2]))
print(json.dumps(list(m.cleanup_orphan_pins(sys.argv[3]))))
""",
            str(tests),
            str(root),
            oid,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("index_present", [True, False])
def test_cleanup_preflights_authority_before_removing_orphan_pins(tmp_path, monkeypatch, index_present):
    manager, candidate, plan = pending_publication(tmp_path)
    prepared = manager.prepare_publication(plan)
    manager.complete_publication(prepared)
    repo = manager.world_store.repo
    if not index_present:
        repo.references.delete(manager._pubret._active_lease_index()._index._ref)
    workspace_repo = manager.store("store_workspace").repo
    before_world = {ref: str(repo.references[ref].target) for ref in repo.references}
    before_workspace = {ref: str(workspace_repo.references[ref].target) for ref in workspace_repo.references}

    def unreadable():
        raise InvalidRepositoryStateError("lease enumeration unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(manager._pubret, "_active_publication_lease_refs", unreadable)
        with pytest.raises(InvalidRepositoryStateError, match="lease enumeration unavailable"):
            manager.cleanup_orphan_pins(plan.world_oid)
    assert {ref: str(repo.references[ref].target) for ref in repo.references} == before_world
    assert {ref: str(workspace_repo.references[ref].target) for ref in workspace_repo.references} == before_workspace
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.expected_oid
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    deleted = reopened_cleanup(tmp_path, plan.world_oid)
    assert set(deleted) & set(before_workspace)
    assert set(deleted) & set(before_world)
    assert reopened_cleanup(tmp_path, plan.world_oid) == []


@pytest.mark.parametrize("cleanup", ["release", "stale"])
def test_lease_cleanup_preflights_the_whole_batch(tmp_path, monkeypatch, cleanup):
    manager, candidate, plan = pending_publication(tmp_path)
    owner = manager._pubret
    refs = owner._write_publication_leases(
        ("refs/worlds/first", "refs/worlds/second"), manager.world_store.read_world_commit(plan.world_oid)
    )
    repo = manager.world_store.repo
    before = {ref: str(repo.references[ref].target) for ref in repo.references}
    from vcs_core import _publication_retention_controller as retention

    original = retention._read_publication_lease

    def unreadable(repo, ref):
        if ref == refs[1]:
            raise InvalidRepositoryStateError("later lease unreadable")
        return original(repo, ref)

    def stale(lease, **kwargs):
        if lease.authority_ref == "refs/worlds/second":
            raise InvalidRepositoryStateError("later journal unreadable")
        return True

    with monkeypatch.context() as patch:
        if cleanup == "release":
            patch.setattr(retention, "_read_publication_lease", unreadable)
        else:
            patch.setattr(owner, "_publication_lease_is_stale", stale)
        with pytest.raises(InvalidRepositoryStateError, match=r"later .* unreadable"):
            if cleanup == "release":
                owner._release_publication_leases(refs, world_oid=plan.world_oid)
            else:
                manager.cleanup_stale_publication_leases(abandon_journalless=True)
    assert {ref: str(repo.references[ref].target) for ref in repo.references} == before
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    if cleanup == "release":
        owner._release_publication_leases(refs, world_oid=plan.world_oid)
    else:
        assert set(manager.cleanup_stale_publication_leases(abandon_journalless=True)) == set(refs)
    assert not set(refs) & set(repo.references)


def test_locked_index_refuses_preparation_without_invalidating_or_creating_lease(tmp_path):
    manager, candidate, plan = pending_publication(tmp_path)
    manager.rebuild_active_lease_index()
    ref = manager._pubret._active_lease_index()._index._ref
    repo = manager.world_store.repo
    before = str(repo.references[ref].target)
    lock = Path(repo.path) / (ref + ".lock")
    lock.write_text("unknown writer\n")
    with pytest.raises(InvalidRepositoryStateError, match="failed to update ref"):
        manager.prepare_publication(plan)
    assert lock.read_text() == "unknown writer\n"
    assert str(repo.references[ref].target) == before
    assert not manager._active_publication_lease_targets()
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.expected_oid
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    # The failed operation did not promise world pins; its staged candidate remains readable.
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    lock.unlink()  # This test owns the synthetic obstruction; no writer was started.
    manager.prepare_publication(plan)
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    assert plan.world_oid in manager._active_publication_lease_targets()


@pytest.mark.parametrize("method", ["pin_world_closure", "write_world_retention_receipt"])
@pytest.mark.parametrize("after_write", [False, True])
def test_partial_preparation_preserves_lease_and_candidate_for_retry(tmp_path, monkeypatch, method, after_write):
    manager, candidate, plan = pending_publication(tmp_path)
    original = getattr(manager._pubret, method)

    def fail(*args, **kwargs):
        if after_write:
            original(*args, **kwargs)
        raise InvalidRepositoryStateError("storage operation failed")

    with monkeypatch.context() as patch:
        patch.setattr(manager._pubret, method, fail)
        with pytest.raises(InvalidRepositoryStateError, match="storage operation failed"):
            manager.prepare_publication(plan)
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.expected_oid
    assert plan.world_oid in manager._active_publication_lease_targets()
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    expected = manager.store("store_workspace").read_revision_payload(candidate.head)
    publication = manager.prepare_publication(plan)
    assert manager.advance_publication(publication)
    manager.complete_publication(publication)
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.world_oid
    assert manager.store("store_workspace").read_revision_payload(candidate.head) == expected
    assert reopened_cleanup(tmp_path, plan.world_oid) == []


def test_failed_index_removal_reports_incomplete_cleanup_after_selection(tmp_path):
    manager, candidate, plan = pending_publication(tmp_path)
    publication = manager.prepare_publication(plan)
    assert manager.advance_publication(publication)
    ref = manager._pubret._active_lease_index()._index._ref
    lock = Path(manager.world_store.repo.path) / (ref + ".lock")
    lock.write_text("unknown writer\n")
    with pytest.raises(InvalidRepositoryStateError, match="failed to update ref"):
        manager.complete_publication(publication)
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.world_oid
    assert plan.world_oid in manager._active_lease_targets_via_index()
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    assert lock.exists()
    lock.unlink()
    manager.rebuild_active_lease_index()
    assert not manager._active_lease_targets_via_index()


def test_unreadable_open_journal_is_not_journalless_abandonment(tmp_path):
    import pygit2
    from vcs_core.testing import operation_journal_ref

    manager, candidate, plan = pending_publication(tmp_path)
    publication = manager.prepare_publication(plan)
    repo = manager.world_store.repo
    sig = pygit2.Signature("test", "test@example.invalid")
    malformed = repo.create_commit(None, sig, sig, "malformed journal", repo.TreeBuilder().write(), [])
    repo.references.create(operation_journal_ref("open", "protection"), malformed)
    with pytest.raises(InvalidRepositoryStateError):
        manager.cleanup_stale_publication_leases(abandon_journalless=True)
    assert set(publication.lease_refs) <= set(repo.references)
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    assert manager.store("store_workspace").read_revision_payload(candidate.head)


@pytest.mark.parametrize("fault", ["malformed", "wrong_identity", "missing_world", "enumeration"])
def test_incomplete_lease_authority_blocks_reconstruction_and_cleanup(tmp_path, monkeypatch, fault):
    import pygit2
    import vcs_core._publication_retention_controller as retention

    manager, candidate, plan = pending_publication(tmp_path)
    publication = manager.prepare_publication(plan)
    repo = manager.world_store.repo
    ref = publication.lease_refs[0]
    if fault == "malformed":
        sig = pygit2.Signature("test", "test@example.invalid")
        repo.references.create(
            ref, repo.create_commit(None, sig, sig, "bad", repo.TreeBuilder().write(), []), force=True
        )
    elif fault in {"wrong_identity", "missing_world"}:
        from dataclasses import replace

        lease = retention._read_publication_lease(repo, ref)
        if fault == "wrong_identity":
            lease = replace(lease, world_store_id="another-installation")
        else:
            lease = replace(lease, world_oid="f" * 40)
        repo.references.create(ref, retention._write_publication_lease(repo, lease), force=True)
    else:

        def unreadable():
            raise InvalidRepositoryStateError("lease enumeration failed")

        monkeypatch.setattr(manager._pubret, "_active_publication_lease_refs", unreadable)
    # A missing accelerator must not turn unreadable authority into an empty protection set.
    index_ref = manager._pubret._active_lease_index()._index._ref
    repo.references.delete(index_ref)
    pins = set(manager.store("store_workspace").repo.references)
    with pytest.raises((InvalidRepositoryStateError, KeyError)):
        manager.cleanup_orphan_pins(plan.world_oid)
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    assert set(manager.store("store_workspace").repo.references) == pins
    report = manager.fsck_world_deep(plan.world_oid)
    assert not report.ok
    assert "active_lease_authority_unreadable" in {issue.code for issue in report.issue_details}
    assert set(manager.store("store_workspace").repo.references) == pins


def test_late_index_add_error_leaves_conservative_reservation(tmp_path, monkeypatch):
    manager, candidate, plan = pending_publication(tmp_path)
    original = manager._pubret._record_lease_index

    def late_error(**kwargs):
        original(**kwargs)
        raise InvalidRepositoryStateError("index response failed after write")

    with monkeypatch.context() as patch:
        patch.setattr(manager._pubret, "_record_lease_index", late_error)
        with pytest.raises(InvalidRepositoryStateError, match="response failed"):
            manager.prepare_publication(plan)
    assert not manager._active_publication_lease_refs()
    assert plan.world_oid in manager._active_lease_targets_via_index()
    assert reopened_cleanup(tmp_path, plan.world_oid) == []
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
    publication = manager.prepare_publication(plan)
    assert manager.advance_publication(publication)
    manager.complete_publication(publication)
    assert manager.read_world(DEFAULT_GROUND_REF).oid == plan.world_oid


def test_missing_lease_closure_blocks_destructive_cleanup(tmp_path, monkeypatch):
    manager, candidate, plan = pending_publication(tmp_path)
    manager.prepare_publication(plan)
    pins = set(manager.store("store_workspace").repo.references)
    original = manager._pubret.compute_publish_retention_closure

    def unavailable(oid):
        if oid == plan.world_oid:
            raise InvalidRepositoryStateError("required leased closure unavailable")
        return original(oid)

    monkeypatch.setattr(manager._pubret, "compute_publish_retention_closure", unavailable)
    with pytest.raises(InvalidRepositoryStateError, match="closure unavailable"):
        manager.cleanup_orphan_pins(plan.world_oid)
    assert set(manager.store("store_workspace").repo.references) == pins
    assert manager.store("store_workspace").read_revision_payload(candidate.head)
