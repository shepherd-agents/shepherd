"""Witnesses for the six selected/exact-binding reads on ``VcsCore``.

These cases pin the branches of ``read_selected_binding_revision``,
``read_selected_binding_revision_with_head``, ``read_selected_binding_json_entry``,
``read_selected_binding_json_entries``, ``read_binding_revision`` and
``read_trace_revision`` that the selectable-dispatch tests leave unobserved: absence
before any world and when a world lacks the binding, scoped versus ground resolution,
addressable entry reads over a real keyed tree, foreign store/resource refusal, the
unselected-binding fallback, argument validation, the explicit-head trace read, the
named unknown/malformed exact-head failures and malformed stored records. Real stores
throughout. The component behind them is ``vcs_core._selected_binding_reader``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

import pygit2
import pytest
from vcs_core import (
    InvalidRepositoryStateError,
    MalformedRevisionHeadError,
    UnknownRevisionHeadError,
    build_builtin_substrate_context,
)
from vcs_core.git_store import build_tree, create_commit_with_recovery
from vcs_core.runtime_api import CommandRequest, DriverContext, DriverIngressResult, find_trace_revision
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.spi import (
    BaseSubstrateDriver,
    CapabilitySet,
    CommandSpec,
    DriverSchema,
    IngressRequest,
    KeyedJsonPut,
    KeyedJsonTreeDraft,
    ObservationDraft,
    ParamSpec,
    PayloadDescriptorClaim,
    RawFilePut,
    RevisionStorageProfile,
    TransitionDraft,
    UnsupportedRequestError,
)
from vcs_core.store import Store
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.vcscore import VcsCore

from ...support.overlays import MockOverlayBackend
from .test_selectable_driver_dispatch import _hybrid_payload, _world_publishing_run

RUNS_BINDING = "shepherd.runs"
RUNS_STORE_ID = "store_shepherd_runs"
ROW_KEY_PATH = "runs/by-ref/ru/run-1.json"  # relative to the keyed tree's ``data`` content root
ROW_PATH = f"data/{ROW_KEY_PATH}"
ROW0_KEY_PATH = "runs/by-ref/ru/run-0.json"
ROW0_PATH = f"data/{ROW0_KEY_PATH}"


@dataclass(frozen=True)
class _KeyedRunsDriver(BaseSubstrateDriver):
    """Selectable keyed-json-tree driver over the installed runs store. Test support only."""

    store_id: str = RUNS_STORE_ID
    binding: str = RUNS_BINDING
    role: str = "test.Runs"
    driver_id: str = "test.keyed_runs"
    driver_version: str = "v1"
    materialization_class: str = "external"
    lifecycle_class: str = "evidence"

    @property
    def capabilities(self) -> CapabilitySet:
        return CapabilitySet(accepts=frozenset({CommandRequest}), selectable=True)

    def describe(self) -> DriverSchema:
        return DriverSchema(
            driver_id=self.driver_id,
            driver_version=self.driver_version,
            capabilities=self.capabilities,
            storage_profile=RevisionStorageProfile(
                shape="keyed-json-tree", authority_role="authority", growth_bound="unbounded"
            ),
            commands={
                "publish": CommandSpec(
                    description="Publish one keyed-tree revision.",
                    projectable=False,
                    params={
                        "payload": ParamSpec(type="object", description="manifest"),
                        "content": ParamSpec(type="object", description="keyed-tree draft", projectable=False),
                    },
                )
            },
        )

    def prepare(self, context: DriverContext, request: IngressRequest) -> DriverIngressResult:
        if not isinstance(request, CommandRequest) or request.command != "publish":
            raise UnsupportedRequestError(driver_id=self.driver_id, request_type=type(request))
        params: dict[str, Any] = dict(request.params)
        payload = dict(params["payload"])
        claim = PayloadDescriptorClaim.for_json_payload(payload)
        observation = ObservationDraft(
            observation_id="payload",
            evidence_kind=f"{request.ingress_kind}:test-publish",
            stable_observation={"binding": context.binding, "payload_digest": claim.payload_digest},
            mechanism=self.driver_id,
        )
        return DriverIngressResult(
            observations=(observation,),
            transitions=(
                TransitionDraft(
                    transition_id="primary",
                    semantic_op="test-publish",
                    payload=payload,
                    observation_ids=(observation.observation_id,),
                    base_heads=context.base_heads,
                    payload_descriptor_claim=claim,
                    materialization_class=self.materialization_class,
                    content=params["content"],
                ),
            ),
        )


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    store = Store(str(root / ".vcscore"))
    ctx = build_builtin_substrate_context(store, workspace=root, config={})
    backend = MockOverlayBackend()
    mg = VcsCore(
        str(root),
        substrates=[
            MarkerSubstrate(ctx),
            FilesystemSubstrate(ctx, backend=backend),
            TaskTraceSubstrateDriver(),
            _KeyedRunsDriver(),
        ],
        store=store,
    )
    mg.activate()
    yield mg, backend
    mg.deactivate()


def _publish_runs(
    mg: VcsCore,
    *,
    scope=None,
    base_head: str | None = None,
    status: str = "ok",
    raw: tuple[RawFilePut, ...] = (),
) -> str:
    """Publish two keyed rows, drafted in reverse path order so read-back ordering is observable."""
    manifest = {"schema": "test/runs", "record_count": 2}
    puts = (
        KeyedJsonPut("run-1", ROW_KEY_PATH, {"run_ref": "run-1", "status": status}),
        KeyedJsonPut("run-0", ROW0_KEY_PATH, {"run_ref": "run-0", "status": status}),
    )
    content = KeyedJsonTreeDraft(manifest, base_head, puts, raw_puts=raw)
    outcome = mg.exec(
        RUNS_BINDING, "publish", scope=mg.ground if scope is None else scope, payload=manifest, content=content
    )
    return outcome.oids[0]


def _selected_reads(mg: VcsCore, binding: str, *, scope=None) -> tuple[object, ...]:
    return (
        mg.read_selected_binding_revision(binding, scope=scope),
        mg.read_selected_binding_revision_with_head(binding, scope=scope),
        mg.read_selected_binding_json_entry(binding, "revision.json", scope=scope),
    )


def test_selected_reads_are_absent_before_any_world_and_when_a_world_lacks_the_binding(env) -> None:
    mg, backend = env
    assert mg.world_oid() is None
    for binding in ("trace", RUNS_BINDING):
        assert _selected_reads(mg, binding) == (None, None, None)
        assert mg.read_selected_binding_json_entries(binding, "data") == ()
    assert mg.read_trace_revision() is None

    _world_publishing_run(mg, backend, "run-one")
    assert mg.world_oid() is not None
    for binding in ("trace", RUNS_BINDING, "no-such-binding"):
        assert _selected_reads(mg, binding) == (None, None, None)
        assert mg.read_selected_binding_json_entries(binding, "data") == ()
    assert mg.read_trace_revision() is None


def test_selected_revision_with_head_carries_the_full_store_identity(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    outcome = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:one"))
    selected = mg.read_selected_binding_revision_with_head("trace")
    assert selected is not None
    assert (selected.binding, selected.store_id, selected.resource_id, selected.head) == (
        "trace",
        "store_trace",
        "shepherd-trace:main",
        outcome.oids[0],
    )
    assert selected.payload == mg.read_selected_binding_revision("trace")


def test_selected_entry_reads_resolve_addressable_blobs_in_the_selected_keyed_tree(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    head = _publish_runs(mg)
    assert mg.read_selected_binding_revision_with_head(RUNS_BINDING).head == head
    assert mg.read_selected_binding_revision(RUNS_BINDING) == {"schema": "test/runs", "record_count": 2}

    assert mg.read_selected_binding_json_entry(RUNS_BINDING, ROW_PATH) == {"run_ref": "run-1", "status": "ok"}
    assert mg.read_selected_binding_json_entry(RUNS_BINDING, "data/runs/by-ref/ru/missing.json") is None
    # Rows come back in path order although the draft listed run-1 before run-0. Git already orders
    # tree entries, so this pins the output order, not the reader's own sort.
    assert mg.read_selected_binding_json_entries(RUNS_BINDING, "data/runs/by-ref") == (
        (ROW0_PATH, {"run_ref": "run-0", "status": "ok"}),
        (ROW_PATH, {"run_ref": "run-1", "status": "ok"}),
    )
    assert mg.read_selected_binding_json_entries(RUNS_BINDING, "data/none") == ()


def test_selected_entry_reads_refuse_non_object_json_and_invalid_paths(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    _publish_runs(mg, raw=(RawFilePut("list.json", b"[1, 2]"),))
    with pytest.raises(InvalidRepositoryStateError, match="not a JSON object"):
        mg.read_selected_binding_json_entry(RUNS_BINDING, "data/list.json")
    with pytest.raises(InvalidRepositoryStateError, match="not a JSON object"):
        mg.read_selected_binding_json_entries(RUNS_BINDING, "data")
    for path in ("", "/data/list.json", "data/../list.json"):
        with pytest.raises(ValueError, match="revision entry path"):
            mg.read_selected_binding_json_entry(RUNS_BINDING, path)
        with pytest.raises(ValueError, match="revision entry path"):
            mg.read_selected_binding_json_entries(RUNS_BINDING, path)


def test_scoped_reads_resolve_the_scope_world_and_ground_stays_unselected(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    scope = mg.fork(mg.ground, "child", hints={"isolated": True})
    outcome = mg.exec("trace", "append", scope=scope, payload=_hybrid_payload("frontier:scoped"))
    head = outcome.oids[0]

    assert mg.read_selected_binding_revision("trace", scope=scope)["frontier_id"] == "frontier:scoped"
    assert mg.read_selected_binding_revision_with_head("trace", scope=scope).head == head
    assert mg.read_trace_revision(scope=scope)["frontier_id"] == "frontier:scoped"
    assert mg.read_selected_binding_revision("trace") is None
    assert mg.read_trace_revision() is None
    assert find_trace_revision(mg, run_ref="run_w2", payload=_hybrid_payload("frontier:scoped")) is None

    # Unselected on ground: the bound driver's store_id is the fallback, the head still dereferences.
    assert mg.read_binding_revision("trace", head)["frontier_id"] == "frontier:scoped"
    assert mg.read_binding_revision("trace", head, resource_id="shepherd-trace:main")["frontier_id"] == (
        "frontier:scoped"
    )
    with pytest.raises(ValueError, match=r"^store 'store_trace' resource_id 'shepherd-trace:main' does not match"):
        mg.read_binding_revision("trace", head, resource_id="foreign")
    # Selected on the scope: the world's identity is validated before the store is opened.
    assert mg.read_binding_revision("trace", head, scope=scope, store_id="store_trace") is not None
    with pytest.raises(ValueError, match="selected store_id 'store_trace' does not match expected 'store_nowhere'"):
        mg.read_binding_revision("trace", head, scope=scope, store_id="store_nowhere")
    with pytest.raises(ValueError, match="selected resource_id 'shepherd-trace:main' does not match expected"):
        mg.read_binding_revision("trace", head, scope=scope, resource_id="foreign")


def test_scoped_entry_reads_resolve_the_scope_world_not_ground(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    ground_head = _publish_runs(mg, status="ground")
    scope = mg.fork(mg.ground, "child", hints={"isolated": True})
    scoped_head = _publish_runs(mg, scope=scope, base_head=ground_head, status="scoped")
    assert scoped_head != ground_head
    assert mg.read_selected_binding_revision_with_head(RUNS_BINDING, scope=scope).head == scoped_head
    assert mg.read_selected_binding_revision_with_head(RUNS_BINDING).head == ground_head

    for read_scope, status in ((scope, "scoped"), (None, "ground")):
        row = {"run_ref": "run-1", "status": status}
        assert mg.read_selected_binding_json_entry(RUNS_BINDING, ROW_PATH, scope=read_scope) == row
        rows = dict(mg.read_selected_binding_json_entries(RUNS_BINDING, "data/runs/by-ref", scope=read_scope))
        assert rows[ROW_PATH] == row
        assert rows[ROW0_PATH]["status"] == status


def test_binding_revision_refuses_unresolvable_stores(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    head = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:one")).oids[0]
    with pytest.raises(ValueError, match="store_id is required to read unselected binding 'no-such-binding'"):
        mg.read_binding_revision("no-such-binding", head)
    with pytest.raises(KeyError, match="no substrate store 'store_nowhere'"):
        mg.read_binding_revision("no-such-binding", head, store_id="store_nowhere")
    # An explicit store_id for an unselected binding is used as given; a foreign head is loud and named.
    with pytest.raises(
        UnknownRevisionHeadError, match=rf"^substrate store '{RUNS_STORE_ID}' has no revision head"
    ) as unknown:
        mg.read_binding_revision("no-such-binding", head, store_id=RUNS_STORE_ID)
    assert isinstance(unknown.value, KeyError)
    with pytest.raises(MalformedRevisionHeadError, match="'not-a-head' for substrate store 'store_trace'") as bad:
        mg.read_binding_revision("trace", "not-a-head")
    assert isinstance(bad.value, ValueError)


def test_reads_validate_their_arguments_before_touching_storage(env) -> None:
    mg, _ = env
    with pytest.raises(ValueError, match="binding_name is required"):
        mg.read_selected_binding_revision_with_head("")
    with pytest.raises(ValueError, match="binding_name is required"):
        mg.read_selected_binding_json_entry("", "revision.json")
    with pytest.raises(ValueError, match="binding_name is required"):
        mg.read_selected_binding_json_entries("", "data")
    with pytest.raises(ValueError, match="binding_name is required"):
        mg.read_binding_revision("", "0" * 40)
    with pytest.raises(ValueError, match="head is required"):
        mg.read_binding_revision("trace", "")


def test_trace_revision_reads_explicit_heads_independently_of_selection(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    first = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:first")).oids[0]
    second = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:second")).oids[0]
    assert mg.read_trace_revision(first)["frontier_id"] == "frontier:first"
    assert mg.read_trace_revision(second) == mg.read_trace_revision()
    assert mg.read_trace_revision(first) == mg.read_binding_revision("trace", first)
    with pytest.raises(
        UnknownRevisionHeadError, match=r"^substrate store 'store_trace' has no revision head"
    ) as unknown:
        mg.read_trace_revision("0" * 40)
    assert isinstance(unknown.value, KeyError)
    with pytest.raises(MalformedRevisionHeadError, match="is not a Git object id") as bad:
        mg.read_trace_revision("zz")
    assert isinstance(bad.value, ValueError)


def test_trace_recovery_uses_exact_ground_history_after_successor(env) -> None:
    mg, _ = env
    payload = _hybrid_payload("frontier:one")
    assert find_trace_revision(mg, run_ref="run_w2", payload=payload) is None
    first = mg.exec("trace", "append", scope=mg.ground, payload=payload).oids[0]
    assert find_trace_revision(mg, run_ref="run_w2", payload=payload) == first
    successor = dict(_hybrid_payload("frontier:two"), run_ref="run_two", trace_owner_id="task:w2:run2")
    second = mg.exec("trace", "append", scope=mg.ground, payload=successor).oids[0]
    before = mg.world_oid()
    assert find_trace_revision(mg, run_ref="run_w2", payload=payload) == first
    assert find_trace_revision(mg, run_ref="run_two", payload=mg.read_trace_revision(second)) == second
    assert mg.world_oid() == before
    assert mg.read_trace_revision()["run_ref"] == "run_two"
    with pytest.raises(ValueError, match="exact run identity"):
        find_trace_revision(mg, run_ref="run_w2", payload=successor)


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},  # Python considers True and 1 equal, their canonical bytes differ.
        {"trace_owner_id": "foreign", "frontier_id": "foreign"},
        {"run_ref": "foreign", "frontier_id": "foreign"},
        {"run_ref": "foreign", "trace_owner_id": "foreign"},
    ],
)
def test_trace_recovery_refuses_conflicting_history_even_below_exact_match(env, change) -> None:
    mg, _ = env
    payload = dict(_hybrid_payload("frontier:one"), extra=True)
    mg.exec("trace", "append", scope=mg.ground, payload={**payload, **change})
    mg.exec("trace", "append", scope=mg.ground, payload=payload)
    with pytest.raises(InvalidRepositoryStateError, match="Conflicting"):
        find_trace_revision(mg, run_ref="run_w2", payload=payload)


@pytest.mark.parametrize("command", ["checkpoint", "append"])
def test_trace_recovery_refuses_checkpoints_and_duplicate_appends(env, command) -> None:
    mg, _ = env
    payload = _hybrid_payload("frontier:one")
    mg.exec("trace", command, scope=mg.ground, payload=payload)
    mg.exec("trace", "append", scope=mg.ground, payload=payload)
    with pytest.raises(InvalidRepositoryStateError, match="Conflicting" if command == "checkpoint" else "Multiple"):
        find_trace_revision(mg, run_ref="run_w2", payload=payload)


def test_exact_head_reads_refuse_a_torn_stored_payload(env) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    head = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:one")).oids[0]
    repo = mg._world_storage().store("store_trace").repo
    commit = repo[pygit2.Oid(hex=head)]
    assert isinstance(commit, pygit2.Commit)
    torn_payload = dict(mg.read_trace_revision(head))
    torn_payload["frontier_id"] = "frontier:torn"
    torn_tree = build_tree(repo, commit.tree.id, [("revision.json", json.dumps(torn_payload).encode("utf-8"))])
    signature = pygit2.Signature("test", "test@example.invalid")
    torn = str(create_commit_with_recovery(repo, None, signature, signature, "torn", torn_tree, []))

    with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
        mg.read_trace_revision(torn)
    with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
        mg.read_binding_revision("trace", torn, store_id="store_trace", resource_id="shepherd-trace:main")
    # Selection is untouched: the selected head still reads cleanly.
    assert mg.read_trace_revision()["frontier_id"] == "frontier:one"


@pytest.mark.parametrize("corrupt_selected", [False, True], ids=["clean-selection", "torn-selection"])
def test_historical_binding_read_validates_the_selected_payload(env, corrupt_selected: bool) -> None:
    mg, backend = env
    _world_publishing_run(mg, backend, "run-one")
    historical = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:historical")).oids[0]
    historical_payload = mg.read_trace_revision(historical)
    assert historical_payload["frontier_id"] == "frontier:historical"
    selected = mg.exec("trace", "append", scope=mg.ground, payload=_hybrid_payload("frontier:selected")).oids[0]
    selected_payload = mg.read_trace_revision(selected)
    assert selected_payload["frontier_id"] == "frontier:selected"
    assert selected != historical
    assert mg.read_selected_binding_revision_with_head("trace").head == selected
    assert mg.read_trace_revision() == selected_payload
    assert mg.read_binding_revision("trace", historical) == historical_payload

    if corrupt_selected:
        manager = mg._world_storage()
        repo = manager.store("store_trace").repo
        commit = repo[pygit2.Oid(hex=selected)]
        assert isinstance(commit, pygit2.Commit)
        torn_payload = dict(selected_payload, frontier_id="frontier:torn")
        # Keep the valid later revision's metadata while changing only its payload blob.
        torn_tree = build_tree(repo, commit.tree.id, [("revision.json", json.dumps(torn_payload).encode("utf-8"))])
        signature = pygit2.Signature("test", "test@example.invalid")
        torn = str(
            create_commit_with_recovery(
                repo, None, signature, signature, "torn selection", torn_tree, commit.parent_ids
            )
        )
        assert isinstance(repo[pygit2.Oid(hex=torn)], pygit2.Commit)
        with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
            mg.read_trace_revision(torn)

        world = manager.read_world(mg.world_oid())
        heads = world.snapshot.by_binding()
        heads["trace"] = replace(heads["trace"], head=torn)
        # Fault injection into this temporary store only: an unsafe world models a damaged
        # selection. Ordinary publication must not admit the digest-invalid revision.
        torn_world = manager.create_unsafe_world(
            snapshot=replace(world.snapshot, heads=tuple(heads.values())),
            transition=world.transition,
            operation_final=world.operation_final,
            parents=world.parent_oids,
        )
        manager.world_store.repo.references[mg.ground.ref].set_target(pygit2.Oid(hex=torn_world))
        assert manager.read_world(mg.world_oid()).snapshot.head_for("trace").head == torn
        with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
            mg.read_trace_revision()
        with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
            find_trace_revision(mg, run_ref="run_w2", payload=historical_payload)

    # Both cases keep the caller-named historical revision intact and explicitly readable.
    assert mg.read_trace_revision(historical) == historical_payload
    if corrupt_selected:
        with pytest.raises(InvalidRepositoryStateError, match="payload_digest disagrees"):
            mg.read_binding_revision("trace", historical, store_id="store_trace", resource_id="shepherd-trace:main")
    else:
        assert (
            mg.read_binding_revision("trace", historical, store_id="store_trace", resource_id="shepherd-trace:main")
            == historical_payload
        )
