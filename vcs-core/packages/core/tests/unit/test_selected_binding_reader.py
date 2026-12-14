# under-test: vcs_core._selected_binding_reader
"""Decision witnesses for ``SelectedBindingReader`` without a ``VcsCore`` or a workspace.

The reader is built from its three capabilities only (a world-storage accessor, a
scope-to-world resolver and a bindings-map accessor) over in-memory stand-ins for the
manager and substrate stores. The real-store behavior witnesses live in
``tests/integration/vcscore/test_selected_binding_reads.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from vcs_core import (
    InvalidRepositoryStateError,
    MalformedRevisionHeadError,
    SelectedBindingRevision,
    UnknownRevisionHeadError,
)
from vcs_core._selected_binding_reader import SelectedBindingReader

WORLD = "w" * 40
HEAD_A = "a" * 40
HEAD_OLD = "b" * 40
MISSING = "0" * 40


@dataclass
class _Store:
    store_id: str
    resource_id: str
    payloads: dict[str, dict[str, object]]
    entries: dict[tuple[str, str], dict[str, object]] = field(default_factory=dict)
    reads: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def identity(self) -> SimpleNamespace:
        return SimpleNamespace(store_id=self.store_id, resource_id=self.resource_id)

    @property
    def repo(self) -> SimpleNamespace:
        return SimpleNamespace(get=lambda oid: self.payloads.get(str(oid)))

    def _require(self, head: str) -> None:
        if head not in self.payloads:
            raise KeyError(head)  # what the Git object lookup raises for an absent object

    def read_revision_payload(self, head: str) -> dict[str, object]:
        self.reads.append(("payload", head))
        self._require(head)
        return self.payloads[head]

    def read_revision_json_entry(self, head: str, path: str) -> dict[str, object] | None:
        self.reads.append(("entry", head, path))
        self._require(head)
        return self.entries.get((head, path))

    def read_revision_json_entries(self, head: str, prefix: str) -> tuple[tuple[str, dict[str, object]], ...]:
        self.reads.append(("entries", head, prefix))
        self._require(head)
        return tuple(sorted((path, value) for (h, path), value in self.entries.items() if h == head))


class _Manager:
    def __init__(self, stores: dict[str, _Store], worlds: dict[str, dict[str, SimpleNamespace]]) -> None:
        self._stores = stores
        self._worlds = worlds
        self.worlds_read: list[str] = []

    def read_world(self, world: str) -> SimpleNamespace:
        self.worlds_read.append(world)
        heads = dict(self._worlds[world])
        return SimpleNamespace(snapshot=SimpleNamespace(by_binding=lambda: dict(heads)))

    def store(self, store_id: str) -> _Store:
        try:
            return self._stores[store_id]
        except KeyError as exc:
            raise KeyError(f"world installation has no substrate store {store_id!r}") from exc


def _head(binding: str, store: _Store, head: str) -> SimpleNamespace:
    return SimpleNamespace(binding=binding, store_id=store.store_id, resource_id=store.resource_id, head=head)


def _reader(
    manager: _Manager,
    *,
    world: str | None = WORLD,
    bindings: dict[str, Any] | None = None,
) -> SelectedBindingReader:
    return SelectedBindingReader(
        world_storage=lambda: manager,  # type: ignore[arg-type,return-value]
        world_oid=lambda scope: world,
        bindings=lambda: bindings or {},
    )


def _trace_setup() -> tuple[_Store, _Manager]:
    trace = _Store(
        "store_trace", "shepherd-trace:main", {HEAD_A: {"frontier_id": "a"}, HEAD_OLD: {"frontier_id": "old"}}
    )
    return trace, _Manager({"store_trace": trace}, {WORLD: {"trace": _head("trace", trace, HEAD_A)}})


def test_exact_binding_read_checks_the_selected_identity_before_reading_the_head() -> None:
    trace, manager = _trace_setup()
    reader = _reader(manager)
    assert reader.read_binding_revision("trace", HEAD_OLD, store_id="store_trace") == {"frontier_id": "old"}
    trace.reads.clear()
    with pytest.raises(ValueError, match="selected store_id 'store_trace' does not match expected 'store_x'"):
        reader.read_binding_revision("trace", HEAD_OLD, store_id="store_x")
    with pytest.raises(ValueError, match="selected resource_id 'shepherd-trace:main' does not match"):
        reader.read_binding_revision("trace", HEAD_OLD, resource_id="foreign")
    # Only the selected head was read (for its identity); the named head never was.
    assert ("payload", HEAD_OLD) not in trace.reads


def test_selected_payload_corruption_propagates_before_the_historical_binding_read(monkeypatch) -> None:
    trace, manager = _trace_setup()
    reader = _reader(manager)
    corruption = InvalidRepositoryStateError("selected payload_digest disagrees with revision payload")
    read_payload = trace.read_revision_payload

    def read_with_corrupt_selection(head: str) -> dict[str, object]:
        if head == HEAD_A:
            trace.reads.append(("payload", head))
            raise corruption
        return read_payload(head)

    monkeypatch.setattr(trace, "read_revision_payload", read_with_corrupt_selection)
    with pytest.raises(InvalidRepositoryStateError) as refused:
        reader.read_binding_revision("trace", HEAD_OLD, store_id="store_trace", resource_id="shepherd-trace:main")
    assert refused.value is corruption
    assert trace.reads == [("payload", HEAD_A)]
    # The intact old payload remains readable through the selection-independent trace route.
    assert reader.read_trace_revision(HEAD_OLD) == {"frontier_id": "old"}


def test_unselected_binding_falls_back_to_the_bound_driver_store_id() -> None:
    _, manager = _trace_setup()
    unselected = _reader(
        manager, world=None, bindings={"trace": SimpleNamespace(instance=SimpleNamespace(store_id="store_trace"))}
    )
    assert unselected.read_binding_revision("trace", HEAD_OLD) == {"frontier_id": "old"}
    with pytest.raises(ValueError, match=r"^store 'store_trace' resource_id 'shepherd-trace:main' does not match"):
        unselected.read_binding_revision("trace", HEAD_OLD, resource_id="foreign")
    with pytest.raises(ValueError, match="store_id is required to read unselected binding 'trace'"):
        _reader(manager, world=None).read_binding_revision("trace", HEAD_OLD)
    with pytest.raises(KeyError, match="no substrate store 'store_nowhere'"):
        _reader(manager, world=None).read_binding_revision("trace", HEAD_OLD, store_id="store_nowhere")


def test_a_missing_selected_head_stays_the_stores_bare_key_error() -> None:
    trace, _ = _trace_setup()
    manager = _Manager({"store_trace": trace}, {WORLD: {"trace": _head("trace", trace, MISSING)}})
    reader = _reader(manager)
    reads = (
        lambda: reader.read_selected_binding_revision_with_head("trace"),
        lambda: reader.read_selected_binding_revision("trace"),
        lambda: reader.read_selected_binding_json_entry("trace", "data/r.json"),
        lambda: reader.read_selected_binding_json_entries("trace", "data"),
        lambda: reader.read_trace_revision(),
        lambda: reader.read_binding_revision("trace", HEAD_OLD),
    )
    # A published snapshot naming an absent head is a custody fault, not a caller error: not translated.
    for read in reads:
        with pytest.raises(KeyError) as missing:
            read()
        assert type(missing.value) is KeyError


def test_store_and_identity_refusals_precede_head_failures() -> None:
    _, manager = _trace_setup()
    selected = _reader(manager)
    unselected = _reader(
        manager, world=None, bindings={"trace": SimpleNamespace(instance=SimpleNamespace(store_id="store_trace"))}
    )
    no_stores = _reader(_Manager({}, {}), world=None)
    for head in ("zz", MISSING):
        with pytest.raises(KeyError, match="no substrate store 'store_nowhere'") as store_miss:
            unselected.read_binding_revision("other", head, store_id="store_nowhere")
        assert type(store_miss.value) is KeyError
        with pytest.raises(KeyError, match="no substrate store 'store_trace'") as trace_store_miss:
            no_stores.read_trace_revision(head)
        assert type(trace_store_miss.value) is KeyError
        with pytest.raises(
            ValueError, match=r"^store 'store_trace' resource_id 'shepherd-trace:main' does not"
        ) as foreign:
            unselected.read_binding_revision("trace", head, resource_id="foreign")
        assert type(foreign.value) is ValueError
        with pytest.raises(ValueError, match="selected store_id 'store_trace' does not match") as selected_store:
            selected.read_binding_revision("trace", head, store_id="store_x")
        assert type(selected_store.value) is ValueError
        with pytest.raises(ValueError, match="selected resource_id 'shepherd-trace:main' does not") as selected_res:
            selected.read_binding_revision("trace", head, resource_id="foreign")
        assert type(selected_res.value) is ValueError


def test_exact_head_failures_are_named_and_keep_their_builtin_bases() -> None:
    trace, manager = _trace_setup()
    reader = _reader(manager)
    reads = (
        lambda head: reader.read_trace_revision(head),
        lambda head: reader.read_binding_revision("trace", head),
    )
    for read in reads:
        trace.reads.clear()
        with pytest.raises(MalformedRevisionHeadError, match="'zz' for substrate store 'store_trace'") as bad:
            read("zz")
        assert isinstance(bad.value, ValueError)
        with pytest.raises(UnknownRevisionHeadError) as unknown:
            read(MISSING)
        assert isinstance(unknown.value, KeyError)
        assert str(unknown.value) == f"substrate store 'store_trace' has no revision head {MISSING!r}"
        assert ("payload", MISSING) not in trace.reads
        assert read(HEAD_OLD) == {"frontier_id": "old"}


def test_selected_reads_share_one_resolution_of_store_and_head() -> None:
    runs = _Store(
        "store_runs",
        "runs:main",
        {HEAD_A: {"schema": "runs"}, HEAD_OLD: {"schema": "old"}},
        entries={(HEAD_A, "data/r.json"): {"run": 1}, (HEAD_OLD, "data/r.json"): {"run": 0}},
    )
    other = _Store("store_other", "other:main", {HEAD_A: {"schema": "other"}})
    manager = _Manager({"store_runs": runs, "store_other": other}, {WORLD: {"runs": _head("runs", runs, HEAD_A)}})
    scopes: list[object] = []

    def reader_on(world: str | None) -> SelectedBindingReader:
        return SelectedBindingReader(
            world_storage=lambda: manager,  # type: ignore[arg-type,return-value]
            world_oid=lambda scope: scopes.append(scope) or world,
            bindings=dict,
        )

    # A miss (no world yet, or a world that does not select the binding) is each method's absent value.
    for reader, binding in ((reader_on(None), "runs"), (reader_on(WORLD), "absent")):
        assert reader.read_selected_binding_revision(binding) is None
        assert reader.read_selected_binding_revision_with_head(binding) is None
        assert reader.read_selected_binding_json_entry(binding, "data/r.json") is None
        assert reader.read_selected_binding_json_entries(binding, "data") == ()
        assert reader.read_trace_revision() is None
    assert runs.reads == other.reads == []
    assert manager.worlds_read == [WORLD] * 5

    # A hit reads the store and head the world snapshot names, on the scope the caller passed.
    scope = SimpleNamespace(ref="refs/vcscore/scopes/child")
    reader = reader_on(WORLD)
    assert reader.read_selected_binding_revision_with_head("runs", scope=scope) == SelectedBindingRevision(
        binding="runs", store_id="store_runs", resource_id="runs:main", head=HEAD_A, payload={"schema": "runs"}
    )
    assert reader.read_selected_binding_revision("runs", scope=scope) == {"schema": "runs"}
    assert reader.read_selected_binding_json_entry("runs", "data/r.json", scope=scope) == {"run": 1}
    assert reader.read_selected_binding_json_entries("runs", "data", scope=scope) == (("data/r.json", {"run": 1}),)
    assert runs.reads == [
        ("payload", HEAD_A),
        ("payload", HEAD_A),
        ("entry", HEAD_A, "data/r.json"),
        ("entries", HEAD_A, "data"),
    ]
    assert other.reads == []
    assert scopes[-4:] == [scope] * 4
