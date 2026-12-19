"""Record-only task selection and faithful caller boundaries; no native execution evidence."""

import copy
import re
from types import SimpleNamespace

import pytest
from shepherd_runtime.nucleus import GitRepo
from support.prepared_records import task_version
from vcs_core.runtime_api import StoredFileImage

from shepherd_dialect.workspace_control import queries
from shepherd_dialect.workspace_control import workspace as workspace_module
from shepherd_dialect.workspace_control.errors import RunStartError, TaskNotFoundError, TaskRegistrationError
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.prepared_task_records import LEDGER_SCHEMA
from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
from shepherd_dialect.workspace_control.task_records import TaskDependencySpec
from shepherd_dialect.workspace_control.task_resolution import resolve_task_graph, select_task


def ledger(*versions):
    tasks = {}
    for version in versions:
        tasks.setdefault(version.task_id, []).append(version.to_json())
    return {"schema": LEDGER_SCHEMA, "tasks": tasks}


def depends(task_id, selector="active"):
    return TaskDependencySpec(task_id, selector)


def parent_task(selector="active", *, status="active"):
    return task_version("parent", status=status, declared_dependencies={"repair": depends("child", selector)})


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("child", "v2"),
        ("child@v1", "v1"),
        ("child@v2", "v2"),
        ("child@v3", "v3"),
        ("missing", None),
        ("child@v9", None),
    ],
)
def test_root_selection_preserves_active_explicit_draft_and_missing(reference, expected):
    versions = (
        task_version("child", "v1", status="superseded"),
        task_version("child", "v2"),
        task_version("child", "v3", status="draft"),
    )
    result = select_task(ledger(*versions), reference)
    assert result == next((version for version in versions if version.version == expected), None)


def test_root_selection_refuses_multiple_active_versions():
    with pytest.raises(ValueError, match="task 'child' has multiple active versions"):
        select_task(ledger(task_version("child"), task_version("child", "v2")), "child")


@pytest.mark.parametrize("reference", ["", "@v1", "child@"])
def test_root_selection_refuses_malformed_reference(reference):
    with pytest.raises(ValueError, match="task_ref must"):
        select_task(ledger(), reference)


def test_leaf_graph_carries_exact_root_lock():
    root = task_version("root")
    graph = resolve_task_graph(ledger(root), root)
    assert graph.root == root.lock
    assert not graph.dependencies
    assert graph.to_record().root == root.lock.node


def test_nested_aliases_select_exact_locks_and_detach_from_payload():
    grand = task_version("grand")
    child = task_version("child", declared_dependencies={"finish": depends("grand")})
    parent = parent_task()
    payload = ledger(parent, child, grand)
    before = copy.deepcopy(payload)
    graph = resolve_task_graph(payload, parent)
    assert graph.root == parent.lock
    assert tuple(graph.dependencies) == ("repair", "repair.finish")
    assert graph.dependencies["repair"].lock == child.lock
    assert graph.dependencies["repair.finish"].lock == grand.lock
    assert graph.dependencies["repair"].selector == "active"
    assert payload == before
    expected = graph.to_json()
    reordered = {**payload, "tasks": dict(reversed(list(payload["tasks"].items())))}
    assert resolve_task_graph(reordered, parent).to_json() == expected
    payload["tasks"]["grand"][0]["lock"]["node"]["task_revision_digest"] = "sha256:" + "0" * 64
    assert graph.to_json() == expected
    assert graph.digest == graph.to_record().digest


def test_shared_descendant_is_kept_under_each_alias_path():
    grand = task_version("grand")
    child = task_version("child", declared_dependencies={"finish": depends("grand")})
    root = task_version("root", declared_dependencies={"left": depends("child"), "right": depends("child")})
    graph = resolve_task_graph(ledger(root, child, grand), root)
    assert set(graph.dependencies) == {"left", "left.finish", "right", "right.finish"}
    assert graph.dependencies["left"].lock == graph.dependencies["right"].lock == child.lock
    assert graph.dependencies["left.finish"].lock == graph.dependencies["right.finish"].lock == grand.lock


def test_explicit_superseded_dependency_is_selected():
    child = task_version("child", status="superseded")
    root = parent_task("v1")
    graph = resolve_task_graph(ledger(root, child), root)
    assert graph.dependencies["repair"].lock == child.lock
    assert graph.dependencies["repair"].selector == "v1"


@pytest.mark.parametrize(
    ("selector", "children", "message"),
    [
        ("active", (), "task dependency 'child' has no active version"),
        ("active", ("draft",), "task dependency 'child' has no active version"),
        ("active", ("active", "active"), "task dependency 'child' has multiple active versions"),
        ("v9", ("active",), "task dependency 'child' has no version 'v9'"),
        ("v1", ("draft",), "task dependency child@v1 is draft"),
        ("latest", ("active",), "unsupported task dependency selector 'latest'"),
    ],
)
def test_dependency_refusals(selector, children, message):
    root = parent_task(selector)
    records = [task_version("child", f"v{index}", status=status) for index, status in enumerate(children, 1)]
    with pytest.raises(TaskRegistrationError, match=re.escape(message)):
        resolve_task_graph(ledger(root, *records), root)


def test_cycle_reports_exact_path():
    root = parent_task()
    child = task_version("child", declared_dependencies={"back": depends("parent")})
    with pytest.raises(TaskRegistrationError, match="parent@v1 -> child@v1 -> parent@v1"):
        resolve_task_graph(ledger(root, child), root)


def test_invalid_dependency_refuses_at_record_construction():
    with pytest.raises(ValueError, match="whitespace"):
        parent_task("bad selector")


@pytest.mark.parametrize("malformation", ["nonobject", "wrong_key", "unrelated"])
def test_workspace_and_query_validation_perimeters_remain_distinct(malformation):
    child = task_version("child")
    payload = ledger(child)
    reference = "child"
    if malformation == "nonobject":
        payload["tasks"]["child"].insert(0, 5)
    elif malformation == "wrong_key":
        payload["tasks"] = {"wrong": payload["tasks"]["child"]}
        reference = "wrong"
    else:
        payload["tasks"]["unrelated"] = [5]
    assert select_task(payload, reference) == child
    with pytest.raises((ValueError, TypeError)):
        queries.get_task(CapturedLedgerReader(payload), reference)


@pytest.mark.parametrize("malformation", ["tasks", "versions", "lock"])
def test_selected_record_parser_preserves_refusals(malformation):
    payload = ledger(task_version("child"))
    if malformation == "tasks":
        payload["tasks"] = 5
        error, message = TaskRegistrationError, "field 'tasks' must be an object"
    elif malformation == "versions":
        payload["tasks"]["child"] = 5
        error, message = TaskRegistrationError, "versions for 'child' must be a list"
    else:
        payload["tasks"]["child"][0]["lock"]["node"]["task_revision_digest"] = "sha256:" + "0" * 64
        error, message = ValueError, "resolved node does not cite the supplied record composition"
    with pytest.raises(error, match=message):
        select_task(payload, "child")


class CapturedLedgerReader:
    """Only captured binding reads are allowed; launch and publication access fail."""

    def __init__(self, payload, *, head="task-head"):
        self.payload = payload
        self.head = head
        self.reads = []

    def read_selected_binding_revision_with_head(self, binding):
        self.reads.append(binding)
        if binding == "workspace":
            return None
        assert binding == TASK_LEDGER_BINDING
        return SimpleNamespace(payload=self.payload, head=self.head)

    def read_selected_binding_revision(self, binding, **kwargs):
        assert kwargs == {"scope": None}
        selected = self.read_selected_binding_revision_with_head(binding)
        return None if selected is None else selected.payload

    def __getattr__(self, name):
        pytest.fail(f"unexpected launch/publication/engine access: {name}")


def run_client(payload, *, head="task-head"):
    reader = CapturedLedgerReader(payload, head=head)
    return workspace_module.RunControlClient(SimpleNamespace(mg=reader)), reader


def invoke(client, caller, reference="parent", **kwargs):
    if caller == "resolve":
        return client.resolve_task(reference, **kwargs)
    if caller == "retained":
        return client._start_retained_workspace_run(reference, flow_context=None, **kwargs)
    return client._start_authority_workspace_run(reference, execution_provider=None, **kwargs)


def test_read_only_root_resolution_keeps_captured_head_and_lock():
    root = task_version("parent")
    client, reader = run_client(ledger(root))
    record = invoke(client, "resolve")
    assert record.task_ledger_head == "task-head"
    assert record.task_lock == root.lock
    assert record.requested_ref == "parent"
    assert reader.reads == [TASK_LEDGER_BINDING]


@pytest.mark.parametrize("caller", ["resolve", "retained", "authority"])
@pytest.mark.parametrize("state", ["missing", "draft"])
def test_callers_refuse_root_before_launch_or_publication(caller, state):
    records = () if state == "missing" else (task_version("parent", status="draft"),)
    client, reader = run_client(ledger(*records))
    error = TaskNotFoundError if state == "missing" else RunStartError
    with pytest.raises(error, match=r"no active task matches|is draft"):
        invoke(client, caller, "parent@v1")
    assert reader.reads == [TASK_LEDGER_BINDING]


def test_missing_task_ledger_head_refuses_before_publication():
    client, reader = run_client(ledger(task_version("parent")), head=None)
    with pytest.raises(RunStartError, match="without a selected task-ledger head"):
        invoke(client, "resolve")
    assert reader.reads == [TASK_LEDGER_BINDING]


@pytest.mark.parametrize("caller", ["retained", "authority"])
@pytest.mark.parametrize("malformed", [False, True])
def test_run_callers_preserve_selective_graph_exception_wrapping(caller, malformed):
    root = parent_task()
    payload = ledger(root)
    if malformed:
        payload = ledger(root, task_version("child"))
        payload["tasks"]["child"][0]["lock"]["node"]["task_revision_digest"] = "sha256:" + "0" * 64
    client, reader = run_client(payload)
    error = ValueError if malformed else RunStartError
    with pytest.raises(error) as caught:
        invoke(client, caller)
    if malformed:
        assert str(caught.value) == "resolved node does not cite the supplied record composition"
        assert caught.value.__cause__ is None
    else:
        assert str(caught.value) == "task dependency resolution failed: task dependency 'child' has no active version"
        assert type(caught.value.__cause__) is TaskRegistrationError
        assert str(caught.value.__cause__) == "task dependency 'child' has no active version"
    assert reader.reads == [TASK_LEDGER_BINDING]


def _handle_task(repo: GitRepo) -> None:
    """Inspect the selected repository."""


@pytest.mark.parametrize("has_grant", [False, True])
def test_value_only_checks_precede_draft_and_graph_validation(has_grant):
    options = {"body": _handle_task} if has_grant else {}
    root = task_version("parent", status="draft", declared_dependencies={"repair": depends("missing")}, **options)
    client, reader = run_client(ledger(root))
    message = (
        "cannot acquire task handle grants" if has_grant else "requires an explicitly initialized workspace baseline"
    )
    with pytest.raises(RunStartError, match=message):
        invoke(client, "retained", "parent@v1", value_only=True)
    assert reader.reads == ([TASK_LEDGER_BINDING] if has_grant else [TASK_LEDGER_BINDING, "workspace"])


class CapturedRegistrationSnapshot:
    """Syntactically valid stored citations; no actual stored-image capability."""

    def __init__(self, version):
        self.payload = ledger(version)
        record = self.payload["tasks"][version.task_id][0]
        for key in ("runtime_image", "task_image"):
            ref = record["artifact_ref"][key]["ref"]
            record["artifact_ref"][key] = StoredFileImage.from_json(
                {
                    "ref": ref,
                    "store_id": "artifacts",
                    "resource_id": "artifacts",
                    "head": "1" * 40,
                    "manifest_path": f"data/images/{ref['digest'][7:]}/manifest.json",
                }
            ).to_json()
        self.reads = []

    def read_selected(self, binding):
        self.reads.append(binding)
        if binding == TASK_ARTIFACT_BINDING:
            return None
        assert binding == TASK_LEDGER_BINDING
        return SimpleNamespace(payload=self.payload, head="ledger-head")


@pytest.mark.parametrize("selector", ["v1", "active"])
def test_admission_direct_selection_keeps_explicit_draft_distinction(selector):
    child = task_version("child", status="draft")
    snapshot = CapturedRegistrationSnapshot(child)
    owner = object.__new__(RegistrationPreparationOwner)
    data = {
        "task_id": "parent",
        "base_version": None,
        "declared_dependencies": {"repair": {"task_id": "child", "selector": selector}},
        "provenance": {"derived_from": [], "produced_by_run": None, "source_identity": None},
    }
    if selector == "v1":
        owner._preflight(data, snapshot)
    else:
        with pytest.raises(ValueError, match="does not resolve in the captured snapshot"):
            owner._preflight(data, snapshot)
    assert snapshot.reads == [TASK_LEDGER_BINDING, TASK_ARTIFACT_BINDING]
    root = parent_task(selector)
    with pytest.raises(TaskRegistrationError, match=r"draft|no active version"):
        resolve_task_graph(ledger(root, child), root)
