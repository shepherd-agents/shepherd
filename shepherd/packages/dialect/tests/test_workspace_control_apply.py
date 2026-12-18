"""Dialect acceptance for the public `apply` settlement verb (T1 task #10, W2.4 matrix).

Crosses the real SPI: `ShepherdWorkspace.apply` / `RunOutput.apply` → the vcs-core
application coordinator, with the D7 authority lane hydrated from the recorded run
authority context (route ``retained_output_application``). Uses the examples harness
for genuinely parallel candidates forked from one basis (the W4 capstone shape).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_EXAMPLES = Path(__file__).resolve().parents[4] / "examples" / "workspace-handles"
if str(_EXAMPLES) not in sys.path:
    sys.path.insert(0, str(_EXAMPLES))

from _support import copy_git_repo, demo_workspace, seed_selected_workspace
from support.apply_checkpoint import copy_closed_workspace
from vcs_core.testing import read_world_workspace_file

import shepherd_dialect.workspace_control.workspace as workspace_module
from shepherd_dialect.workspace_control import WorkspaceControlError

_PATH_TASK_ID = "tests.apply_facade.write_path"
_PATH_TASK_SOURCE = """
from shepherd_runtime.nucleus import GitRepo


def write_path(repo: GitRepo, path: str, text: str) -> dict[str, str]:
    repo.write(path, text.encode())
    return {"path": path}
"""


@dataclass(frozen=True)
class PreparedApplyWorkspace:
    root: Path
    task_version: str
    task_revision_digest: str


def _prepare(ws):
    ws.tasks.register_source(
        task_id=_PATH_TASK_ID,
        module="tests_apply_facade_tasks",
        source_text=_PATH_TASK_SOURCE,
        entrypoint="write_path",
        may_default="ReadWrite",
    )
    repo = seed_selected_workspace(ws)
    return ws.tasks.task(_PATH_TASK_ID), repo


def _checkpoint_metric(event: str, **values: object) -> None:
    target = os.environ.get("SHEPHERD_APPLY_CHECKPOINT_METRICS_DIR")
    if target is None:
        return
    root = Path(target)
    root.mkdir(parents=True, exist_ok=True)
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    with (root / f"{worker}.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": event, **values}) + "\n")


@pytest.fixture(scope="module")
def prepared_apply_template(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PreparedApplyWorkspace]:
    """Register the shared source once in a closed workspace, separately per xdist worker."""
    parent = tmp_path_factory.mktemp("apply-template")
    root = parent / "ws"
    started = time.perf_counter()
    try:
        with demo_workspace(str(root), keep=True) as ws:
            _prepare(ws)
            selected = ws.tasks.get(_PATH_TASK_ID)
            assert selected is not None
            template = PreparedApplyWorkspace(root, selected.version, selected.task_revision_digest)
        logical_bytes = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
        _checkpoint_metric("template", seconds=time.perf_counter() - started, logical_bytes=logical_bytes)
        yield template
    finally:
        if parent.exists():
            shutil.rmtree(parent)
        _checkpoint_metric("template_cleanup", absent=not parent.exists())


@pytest.fixture
def copied_apply_workspace(
    tmp_path: Path, prepared_apply_template: PreparedApplyWorkspace
) -> Iterator[Callable[[], PreparedApplyWorkspace]]:
    """Give each test its own copy and remove it after its last public/CLI assertion."""
    roots: list[Path] = []

    def make_copy() -> PreparedApplyWorkspace:
        root = tmp_path / f"ws-{len(roots)}"
        observation = copy_closed_workspace(prepared_apply_template.root, root)
        roots.append(root)
        _checkpoint_metric("copy", seconds=observation.seconds, route=observation.route)
        return replace(prepared_apply_template, root=root)

    try:
        yield make_copy
    finally:
        for root in roots:
            if root.exists():
                shutil.rmtree(root)
            _checkpoint_metric("copy_cleanup", absent=not root.exists())


def _prepared_from_copy(ws, copied: PreparedApplyWorkspace):
    selected = ws.tasks.get(_PATH_TASK_ID)
    assert selected is not None
    assert (selected.version, selected.task_revision_digest) == (copied.task_version, copied.task_revision_digest)
    task = ws.tasks.task(_PATH_TASK_ID)
    repo = ws.git_repo()
    assert read_world_workspace_file(ws.mg._world_storage(), repo.basis.world_oid, "base.txt") == b"base\n"
    return task, repo


def _run(task, repo, path: str, text: str):
    return task.run(repo=copy_git_repo(repo), args={"path": path, "text": text}, placement="jail")


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_facade_apply_merges_disjoint_delta_with_authority_evidence(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """W2.4 (ii)+(v)+(vi): facade apply on an advanced parent records D7 evidence end-to-end."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run_a = _run(task, repo, "a.txt", "A")
        run_b = _run(task, repo, "b.txt", "B")
        out_b = run_b.output()
        ws.select(run_a.output())

        result = ws.apply(out_b.refresh())
        assert result.settlement.action == "applied"
        assert result.settlement.applied_head != result.settlement.candidate_head  # non-degenerate
        # The facade hydrated the authority lane from the recorded run context (D7).
        assert result.authority_outcome == "allowed"
        assert result.settlement.authority_operation_id == result.authority_operation_id

        # Read-side round-trip: state + joined settlement evidence carry the application.
        refreshed = out_b.refresh()
        assert refreshed.state == "applied"
        evidence = refreshed.settlement_evidence()
        assert evidence.settlement_action == "applied"
        assert evidence.authority_outcome == "allowed"
        assert evidence.authority_operation_id == result.authority_operation_id
        assert evidence.permission_plan_digest is not None
        assert read_world_workspace_file(ws.mg._world_storage(), result.parent_world_after, "a.txt") == b"A"
        assert read_world_workspace_file(ws.mg._world_storage(), result.parent_world_after, "b.txt") == b"B"

        # The next child inherits both settlement commits. Global history
        # selectors are ambiguous, but each receipt still identifies its parent.
        later = _run(task, ws.git_repo(), "later.txt", "later")
        assert out_b.refresh().settlement_evidence().authority_operation_id == result.authority_operation_id
        later.output().discard()

        # The applied output cannot be settled again by either mutating verb.
        with pytest.raises(WorkspaceControlError, match="unconsumed"):
            ws.apply(out_b.refresh())
        with pytest.raises(WorkspaceControlError, match="unconsumed"):
            ws.select(out_b.refresh())


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_facade_apply_overlap_refusal_names_paths_and_recovery_verbs(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """W2.4 (iii facade leg): the D2 overlap refusal surfaces as WorkspaceControlError with paths."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run_a = _run(task, repo, "a.txt", "A")
        run_c = _run(task, repo, "a.txt", "C")  # same path: overlaps after A is selected
        out_c = run_c.output()
        ws.select(run_a.output())

        with pytest.raises(WorkspaceControlError, match=r"overlap.*a\.txt|a\.txt.*overlap") as excinfo:
            ws.apply(out_c.refresh())
        message = str(excinfo.value)
        assert "release/discard" in message  # the recovery path is named, not implied
        assert out_c.refresh().state == "unconsumed"  # refusal consumed nothing


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_facade_apply_degenerate_matches_select_head_but_records_application(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """W2.4 (i): unmoved parent — same head select would produce, but an `applied` receipt (D1a)."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run = _run(task, repo, "only.txt", "ONE")
        output = run.output()

        result = output.apply()  # RunOutput.apply mirror (W2.2)
        assert result.settlement.action == "applied"
        # Degenerate: the published head IS the candidate head — exactly what select publishes.
        assert result.settlement.applied_head == result.settlement.candidate_head
        assert output.refresh().state == "applied"
        assert read_world_workspace_file(ws.mg._world_storage(), result.parent_world_after, "only.txt") == b"ONE"


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_facade_apply_changeset_view_is_invariant_across_settlement(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """W2.4 (xii): the run's world-output view is identical before and after apply."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run_a = _run(task, repo, "a.txt", "A")
        run_b = _run(task, repo, "b.txt", "B")
        out_b = run_b.output()
        ws.select(run_a.output())

        before = out_b.refresh().changeset().changed_paths
        ws.apply(out_b.refresh())
        after = out_b.refresh().changeset().changed_paths
        assert before == after == ("b.txt",)


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_settle_then_refork_uses_current_workspace_frontier(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """ISS-013: later runs diff from the settled tree, not the pre-settlement carrier."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)

        first = _run(task, repo, "a.txt", "A").output()
        first.select()

        second = _run(task, ws.git_repo(), "b.txt", "B").output()
        assert second.changeset().changed_paths == ("b.txt",)
        second.apply()

        third = _run(task, ws.git_repo(), "c.txt", "C").output()
        assert third.changeset().changed_paths == ("c.txt",)
        third.apply()


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
@pytest.mark.parametrize("prefix", ["", "src/data/"], ids=["flat", "nested"])
def test_sibling_apply_then_refork_uses_merged_workspace_tree(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace], prefix: str
) -> None:
    """A three-way application creates a tree in the workspace substrate, outside the scalar store."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        first = _run(task, repo, prefix + "a.txt", "A").output()
        second = _run(task, repo, prefix + "b.txt", "B").output()
        first.select()
        receipt = second.refresh().apply().settlement
        assert receipt.applied_head != receipt.candidate_head

    with demo_workspace(str(copied.root), keep=True) as ws:
        third = _run(ws.tasks.task(_PATH_TASK_ID), ws.git_repo(), prefix + "c.txt", "C").output()
        assert third.changeset().changed_paths == (prefix + "c.txt",)
        third.select()
        world = ws.git_repo().basis.world_oid
        for path, content in (("a.txt", b"A"), ("b.txt", b"B"), ("c.txt", b"C")):
            assert read_world_workspace_file(ws.mg._world_storage(), world, prefix + path) == content


@pytest.mark.parametrize(("verb", "action"), [("select", "selected"), ("apply", "applied")])
@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_settle_content_identical_retained_output_preserves_producer_custody(
    verb: str, action: str, copied_apply_workspace: Callable[[], PreparedApplyWorkspace]
) -> None:
    """ISS-013: a no-op child may carry an older candidate through a newer output world."""
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)

        _run(task, repo, "NOTE.txt", "hello\n").output().select()
        identical = _run(task, ws.git_repo(), "NOTE.txt", "hello\n").output()

        assert identical.changeset().changed_paths == ()
        result = getattr(identical, verb)()
        assert result.settlement.action == action
        assert identical.refresh().state == action


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_facade_apply_fails_closed_when_parent_advances_mid_apply(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace],
) -> None:
    """W2.4 (xi): a stale parent_world_before is never published over (the publish-CAS pin).

    Simulated, not raced (T1 G5): the parent advances via a sibling select injected between
    apply's parent-world read and its publication (VcsCore._lock is an RLock, so the same-thread
    nested settlement is legal); the apply must fail closed and consume nothing.
    """
    copied = copied_apply_workspace()
    with demo_workspace(str(copied.root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run_a = _run(task, repo, "a.txt", "A")
        run_b = _run(task, repo, "b.txt", "B")
        out_a, out_b = run_a.output(), run_b.output()

        from vcs_core import _retained_output_application as app_mod

        real_merge = app_mod._three_way_merge
        state = {"fired": False}

        def merge_then_advance(git_repo, basis, current, cand):
            merged = real_merge(git_repo, basis, current, cand)
            if not state["fired"]:
                state["fired"] = True
                ws.select(out_a.refresh())  # the parent advances AFTER apply read its world
            return merged

        app_mod._three_way_merge = merge_then_advance
        try:
            # B's basis == current parent here, so apply is degenerate unless we force the
            # three-way path: select A first? No — then the injection can't advance further
            # in a conflicting way. Instead: apply B onto the un-advanced parent is degenerate
            # (no merge call), so drive the non-degenerate path by selecting a third run.
            run_c = _run(task, repo, "c.txt", "C")
            ws.select(run_c.output())  # parent advances past A's and B's basis
            with pytest.raises(Exception, match=r"already settled|did not publish|input world|drift|advanced"):
                ws.apply(out_b.refresh())
        finally:
            app_mod._three_way_merge = real_merge
        # Nothing was consumed: B is still settleable once the world stabilizes.
        assert out_b.refresh().state == "unconsumed"
        result = ws.apply(out_b.refresh())
        assert result.settlement.action == "applied"


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_cli_apply_round_trip(
    copied_apply_workspace: Callable[[], PreparedApplyWorkspace], monkeypatch: pytest.MonkeyPatch
) -> None:
    """W2.4 (viii): `shepherd run apply <exact-run-ref>` settles and renders the applied receipt."""
    import json

    from click.testing import CliRunner

    from shepherd_dialect import cli

    copied = copied_apply_workspace()
    root = copied.root
    with demo_workspace(str(root), keep=True) as ws:
        task, repo = _prepared_from_copy(ws, copied)
        run_a = _run(task, repo, "a.txt", "A")
        run_b = _run(task, repo, "b.txt", "B")
        ws.select(run_a.output())
        apply_ref = run_b.run_ref

    monkeypatch.chdir(root)
    runner = CliRunner()

    # Mutation verbs demand exact run identity — selectors refuse (existing contract, F6).
    latest = runner.invoke(cli.main, ["run", "apply", "@latest"])
    assert latest.exit_code != 0
    assert "exact run identity" in latest.output

    result = runner.invoke(cli.main, ["run", "apply", apply_ref, "--binding", "workspace"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["settlement"]["action"] == "applied"
    assert payload["settlement"]["applied_head"] != payload["settlement"]["candidate_head"]

    second = runner.invoke(cli.main, ["run", "apply", apply_ref])
    assert second.exit_code != 0
    assert "unconsumed" in second.output or "already settled" in second.output


def test_facade_guard_gitrepo_noun_stays_verb_free() -> None:
    """W2.4 (ix): `apply` lives on outputs/workspace — never on the GitRepo value noun (G6)."""
    import shepherd as sp

    assert not hasattr(sp.GitRepo, "apply")
    assert not hasattr(sp.GitRepo, "write")
    assert not hasattr(sp.GitRepo, "run")


def test_workspace_module_settlement_kind_map_matches_authority_routes() -> None:
    """The dialect verb→kind map and the vcs-core kind→route map stay total together (g10 seam)."""
    from vcs_core._authority import AUTHORITY_ROUTE_BY_TRANSACTION_KIND

    kinds = {kind for _, kind in workspace_module.ShepherdWorkspace._MUTATING_SETTLEMENT_KINDS.values()}
    assert kinds <= set(AUTHORITY_ROUTE_BY_TRANSACTION_KIND)
    for kind in kinds:
        assert AUTHORITY_ROUTE_BY_TRANSACTION_KIND[kind] == kind


def test_direct_quote_retains_original_input_after_disjoint_application(tmp_path: Path) -> None:
    """A decision may combine disjoint paths without changing the run's snapshot."""
    import shepherd as sp
    from vcs_core import InvalidRepositoryStateError

    from shepherd_dialect.host_bootstrap import initialize_workspace

    (tmp_path / "price").write_text("100")
    initialize_workspace(tmp_path, adopt="worktree", init_git=True, require_git=True)
    with sp.open(tmp_path, backend="copy") as ws:
        source = ws.git_repo()
        price = ws.edit("price", "120", repo=source)
        quote = ws.edit("quote", ws.read_text("price", repo=source), repo=source)
        original = quote.output()
        assert price.select().settlement.action == "selected"
        with pytest.raises(ValueError, match="current selected"):
            ws.edit("late", "100", repo=source)
        with pytest.raises(InvalidRepositoryStateError, match="advanced since child fork"):
            quote.select()
        assert quote.output_state == "unconsumed"
        assert quote.read_text("price") == "100"
        assert ws.read_text("price") == "120"
        receipt = quote.apply()
        assert receipt.settlement.action == "applied"
        assert original.refresh().settlement_ref == quote.output().settlement_ref
        assert quote.output_state == "applied"
        with pytest.raises(WorkspaceControlError, match="unconsumed"):
            original.refresh().select()
    assert (tmp_path / "price").read_text() == "100"
    assert not (tmp_path / "quote").exists()
    with sp.open(tmp_path, backend="copy") as ws:
        reopened = ws.runs[quote.ref]
        assert reopened.read_text("price") == reopened.read_text("quote") == "100"
        assert reopened.changed_paths == ("quote",)
        assert ws.read_text("price") == "120"
        assert ws.read_text("quote") == "100"
        current = ws.git_repo()
        ws.edit("new-quote", ws.read_text("price", repo=current), repo=current).select()
        ws.mg.push()
        assert reopened.read_text("price") == "100"
    assert (tmp_path / "price").read_text() == (tmp_path / "new-quote").read_text() == "120"
    assert (tmp_path / "quote").read_text() == "100"


@pytest.mark.parametrize("alias_content", ["a", "b"])
def test_alias_siblings_preserve_second_decision(tmp_path: Path, alias_content: str) -> None:
    """Two retained spellings cannot be combined, even with identical bytes."""
    import shepherd as sp

    from shepherd_dialect.host_bootstrap import initialize_workspace

    initialize_workspace(tmp_path, adopt="worktree", init_git=True, require_git=True)
    with sp.open(tmp_path, backend="copy") as ws:
        source = ws.git_repo()
        a = ws.edit("Data", "a", repo=source)
        b = ws.edit("data", alias_content, repo=source)
        a.select()
        with pytest.raises(WorkspaceControlError, match="overlap"):
            b.apply()
        assert b.output_state == "unconsumed"
    with sp.open(tmp_path, backend="copy") as ws:
        result = ws.runs[b.ref]
        assert result.output_state == "unconsumed"
        assert result.output().discard().settlement.action == "discarded"
        with pytest.raises(WorkspaceControlError, match="unconsumed"):
            result.discard()
