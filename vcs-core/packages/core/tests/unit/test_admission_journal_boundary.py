# under-test: vcs_core._query_readiness
"""Read-only authority discovery under publication ownership; index absence is not proof."""

from __future__ import annotations

import pygit2
import vcs_core._operation_journal_inventory as oji
import vcs_core._query_readiness as qr
from vcs_core._operation_journal_inventory import probe_operation_journals
from vcs_core._query_readiness import ReadinessRequest, _admission_operation_journal_items
from vcs_core._world_storage_installation import open_or_init_default_world_storage
from vcs_core.testing import WorldStorageManager, operation_journal_ref
from vcs_core.vcscore import VcsCore

_OPEN_A = operation_journal_ref("open", "op-a")
_OPEN_B = operation_journal_ref("open", "op-b")


def _runtime_request(scope_ref: str) -> ReadinessRequest:
    return ReadinessRequest.create(
        command="vcscore.runtime", scope=scope_ref, requested_freshness="locked", allow_best_effort=False
    )


def _open_valid_journal(manager: WorldStorageManager, operation_id: str) -> None:
    manager.open_operation_journal(
        operation_id=operation_id,
        operation_kind="shepherd.task",
        target_ref="refs/vcscore/ground",
        input_world_oid=None,
    )


def test_runtime_admission_scans_authority_once(mg: VcsCore, monkeypatch) -> None:
    """One complete observation reads open journals, without scanning status again."""
    manager = open_or_init_default_world_storage(mg._repo_path)
    _open_valid_journal(manager, "op-a")
    calls = []
    scan = oji.probe_operation_journals

    def counted(repo, **kwargs):
        calls.append(kwargs.get("family"))
        return scan(repo, **kwargs)

    monkeypatch.setattr(oji, "probe_operation_journals", counted)

    def no_status_scan(*args, **kwargs):
        raise AssertionError("admission must not scan all terminal histories")

    monkeypatch.setattr(qr, "probe_operation_journals", no_status_scan)
    result = mg.query_readiness(_runtime_request(mg.ground.ref))
    assert calls == ["open"]
    assert not result.allowed
    assert any(blocker.kind == "operation_journal" for blocker in result.blockers)


def test_admission_excludes_terminal_journals(mg: VcsCore) -> None:
    """Admission returns exactly the open authority over mixed journal states."""
    manager = open_or_init_default_world_storage(mg._repo_path)
    for operation_id in ("op-a", "op-b", "op-c"):
        _open_valid_journal(manager, operation_id)
    manager.fail_operation_journal("op-c", error="boom")
    manager.archive_operation_journal("op-c")  # terminal excluded from both

    bounded = {item.locator for item in _admission_operation_journal_items(mg._repo_path)}
    scan = {item.locator for item in probe_operation_journals(manager.world_store.repo, family="open")}

    assert bounded == scan == {_OPEN_A, _OPEN_B}


# --- Part D: the perf CONTRACT (machine-independent count, not timing) ---


def _inflate_namespace_with_closed_refs(manager: WorldStorageManager, count: int) -> None:
    """Grow the total ref namespace with `count` cheap terminal refs (NOT indexed, NOT open)."""
    repo = manager.world_store.repo
    sig = pygit2.Signature("t", "t@e.invalid")
    filler = repo.create_commit(None, sig, sig, "filler", repo.TreeBuilder().write(), [])
    for index in range(count):
        repo.references.create(operation_journal_ref("closed", f"op-closed-{index}"), filler)


def test_admission_probe_count_is_bounded_by_open_set_not_total_refs(mg: VcsCore, monkeypatch) -> None:
    """Enumeration is O(refs); expensive journal decoding remains O(open)."""
    manager = open_or_init_default_world_storage(mg._repo_path)
    _open_valid_journal(manager, "op-x")
    _open_valid_journal(manager, "op-y")
    _inflate_namespace_with_closed_refs(manager, count=40)  # 40 terminal refs that must NOT be probed
    open_x, open_y = operation_journal_ref("open", "op-x"), operation_journal_ref("open", "op-y")

    probed: list[str] = []
    real_probe_ref = oji.probe_operation_journal_ref

    def _counting_probe_ref(repo, ref, **kwargs):
        probed.append(ref)
        return real_probe_ref(repo, ref, **kwargs)

    monkeypatch.setattr(oji, "probe_operation_journal_ref", _counting_probe_ref)
    items = _admission_operation_journal_items(mg._repo_path)

    assert sorted(probed) == sorted([open_x, open_y])  # exactly the 2 open refs, not the 40 closed
    assert {item.locator for item in items} == {open_x, open_y}


def test_authoritative_open_work_and_admission_is_read_only(tmp_path):
    m = WorldStorageManager.open_or_init(tmp_path, world_store_id="stale-index", stores=())
    _open_valid_journal(m, "first")
    _open_valid_journal(m, "second")
    assert not any("/publishing/open-journal-index/" in ref for ref in m.world_store.repo.references)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert {item.fields["operation_id"] for item in oji.admission_operation_journal_items(m)} == {"first", "second"}
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_admission_observation_excludes_concurrent_journal(tmp_path, monkeypatch):
    from .test_publication_ownership import child, manager, open_operation

    m = manager(tmp_path)
    open_operation(m, "initial")
    scan = oji.probe_operation_journals

    def scan_then_writer(*args, **kwargs):
        refs = scan(*args, **kwargs)
        assert child(tmp_path, "open") == "blocked"
        return refs

    monkeypatch.setattr(oji, "probe_operation_journals", scan_then_writer)
    assert len(oji.admission_operation_journal_items(m)) == 1
    assert child(tmp_path, "open") == "completed"
    assert {item.operation_id for item in m.list_operation_journals(family="open")} == {"initial", "concurrent"}
