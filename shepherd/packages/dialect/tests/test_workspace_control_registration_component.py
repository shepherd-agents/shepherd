"""Public registration publication with real stores and a request-checking worker.

Native parity, override and execution witnesses retain actual source lowering. These cases own
host ingress, canonical publication and version/refusal behavior without launching submitted code.
"""

from __future__ import annotations

import base64
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_register_ceiling_derivation as ceiling_examples
from shepherd import GitRepo  # noqa: TC002 - declaration normalization resolves annotations at runtime
from test_prepared_public_lifecycle import _workspace
from vcs_core.file_images import FileImageManifest
from vcs_core.runtime_api import PreparationCapability, PreparationCleanup, PreparationResult
from vcs_core.spi import ExecutionCapability

from shepherd_dialect.workspace_control import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING, TASK_LEDGER_SCHEMA
from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration
from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
from shepherd_dialect.workspace_control.workspace import TaskRegistrationError

grant_module = ceiling_examples.grant_module

_SOURCE = "from shepherd import GitRepo\n\ndef work(repo: GitRepo, issue: str) -> None:\n    pass\n"


def _declaration(repo: GitRepo, issue: str) -> None:
    """Trusted fixture declaration, never a submitted task body."""


@pytest.fixture
def registration(tmp_path, monkeypatch):
    initial = normalize_declaration(_declaration, intrinsic_policy={}, derive_policy=True).to_json()
    workspace = _workspace(tmp_path, monkeypatch, initial)
    state = SimpleNamespace(workspace=workspace, expected=None, image=None, prepared=0)
    results = {}
    submit = RegistrationPreparationOwner.submit

    def checked_submit(owner, request):
        expected = state.expected
        assert expected is not None, "unexpected registration submission"
        data = request.to_json()
        assert data["entrypoint"] == {"module": expected.module, "qualname": expected.entrypoint}
        assert data["intrinsic_policy"] == expected.policy
        assert [base64.b64decode(blob) for blob in data["content"].values()] == [expected.source.encode()]
        state.image = FileImageManifest.from_json(data["task_image"]).ref
        return submit(owner, request)

    def prepare(_cap, request, **_kwargs):
        expected = state.expected
        assert expected is not None, "unexpected declaration preparation"
        envelope = json.loads(request.stdin)
        assert envelope["entrypoint"] == {"module": expected.module, "qualname": expected.entrypoint}
        assert envelope["intrinsic_policy"] == expected.policy
        assert request.image.image_request.task_image.ref == state.image
        contract = normalize_declaration(
            expected.declaration, intrinsic_policy=expected.policy, derive_policy=not expected.policy
        ).to_json()
        reply = json.dumps({"schema": "shepherd.prepared_declaration.v1", "contract": contract}).encode()
        result = PreparationResult(
            request.attempt_id,
            request.digest,
            "exited",
            0,
            reply,
            b"",
            len(reply),
            0,
            1,
            PreparationCleanup("clean"),
            request.residue_ref,
            profile=request.profile,
        )
        results[request.residue_ref] = result
        state.prepared += 1
        return result

    def no_launch(*_args, **_kwargs):
        pytest.fail("registration component reached confined task launch")

    monkeypatch.setattr(RegistrationPreparationOwner, "submit", checked_submit)
    monkeypatch.setattr(PreparationCapability, "prepare", prepare)
    monkeypatch.setattr(PreparationCapability, "read_result", lambda _cap, ref: results.get(ref))
    monkeypatch.setattr(ExecutionCapability, "launch_confined", no_launch)
    try:
        yield state
    finally:
        workspace.close()


def _expect(
    state, *, module="registration_tasks", entrypoint="work", source=_SOURCE, policy=None, declaration=_declaration
):
    state.expected = SimpleNamespace(
        module=module,
        entrypoint=entrypoint,
        source=source,
        policy={} if policy is None else {"may_default": policy},
        declaration=declaration,
    )


def _import_source(tmp_path, monkeypatch):
    (tmp_path / "registration_tasks.py").write_text(_SOURCE)
    monkeypatch.syspath_prepend(str(tmp_path))
    return "registration_tasks:work"


def _selected(state):
    ws = state.workspace
    return (
        ws.mg.world_oid(),
        ws.mg.read_selected_binding_revision(TASK_LEDGER_BINDING),
        ws.mg.read_selected_binding_revision(TASK_ARTIFACT_BINDING),
        state.prepared,
    )


def _refusal_detail(error):
    parts = []
    while error is not None:
        parts.append(str(error))
        error = error.__cause__
    return "\n".join(parts)


def test_task_register_publishes_versioned_selected_task_ledger(registration, tmp_path, monkeypatch):
    state = registration
    ws = state.workspace
    source = _import_source(tmp_path, monkeypatch)
    _expect(state, policy="ReadOnly")
    v1 = ws.tasks.register(source, may_default="ReadOnly", metadata={"owner": "tests"}).definition
    _expect(state, policy="ReadWrite")
    v2 = ws.tasks.update(v1.task_id, source, base_version=v1.version, may_default="ReadWrite").definition
    assert v1.task_id == "registration_tasks.work"
    assert v1.version == "v1"
    assert v1.artifact_digest == v1.artifact.digest
    assert v2.version == "v2"
    assert v2.status == "active"
    assert ws.tasks.get(v1.task_id) == v2
    assert [(v.version, v.status) for v in ws.tasks.list()] == [("v1", "superseded"), ("v2", "active")]
    payload = ws.mg.read_selected_binding_revision(TASK_LEDGER_BINDING)
    assert payload is not None
    assert payload["schema"] == TASK_LEDGER_SCHEMA
    assert state.prepared == 2


def test_task_update_rejects_missing_or_stale_base_version(registration, tmp_path, monkeypatch):
    state = registration
    ws = state.workspace
    source = _import_source(tmp_path, monkeypatch)
    _expect(state, policy="ReadOnly")
    v1 = ws.tasks.register(source, may_default="ReadOnly").definition
    _expect(state)
    before = _selected(state)
    with pytest.raises(TaskRegistrationError) as refusal:
        ws.tasks.update(v1.task_id, source, base_version="v404")
    assert "task update requires the exact active base version" in _refusal_detail(refusal.value)
    assert _selected(state) == before
    v2 = ws.tasks.update(v1.task_id, source, base_version=v1.version).definition
    assert v2.version == "v2"
    assert ws.tasks.get(v1.task_id) == v2
    before = _selected(state)
    with pytest.raises(TaskRegistrationError) as refusal:
        ws.tasks.update(v1.task_id, source, base_version=v1.version)
    assert "task update requires the exact active base version" in _refusal_detail(refusal.value)
    assert _selected(state) == before


def test_update_source_derives_from_active_base_and_rejects_stale_base(registration):
    state = registration
    ws = state.workspace
    _expect(state, policy="ReadWrite")
    options = {"module": "registration_tasks", "entrypoint": "work", "source_text": _SOURCE, "may_default": "ReadWrite"}
    v1 = ws.tasks.register_source(task_id="source_update.repair", **options).definition
    source_v2 = _SOURCE + "# updated source\n"
    options.update(module="registration_tasks_v2", source_text=source_v2)
    _expect(state, module="registration_tasks_v2", source=source_v2, policy="ReadWrite")
    v2 = ws.tasks.update_source(v1.task_id, base_version=v1.version, **options).definition
    assert v2.version == "v2"
    assert v2.base_version == "v1"
    assert ws.tasks.get(v1.task_id) == v2
    before = _selected(state)
    with pytest.raises(TaskRegistrationError) as refusal:
        ws.tasks.update_source(v1.task_id, base_version=v1.version, **options)
    assert "task update requires the exact active base version" in _refusal_detail(refusal.value)
    assert _selected(state) == before


def test_grant_join_and_no_grant_default_from_import_paths(registration, grant_module):
    module = importlib.import_module(grant_module)
    source = Path(module.__file__).read_text()
    state = registration
    for name, expected, provenance in [
        ("ro_only", "ReadOnly", "derived"),
        ("bare_rw", "ReadWrite", "derived"),
        ("rw_only", "ReadWrite", "derived"),
        ("mixed", "ReadWrite", "derived"),
        ("no_grant", "ReadWrite", "default"),
    ]:
        _expect(state, module=grant_module, entrypoint=name, source=source, declaration=getattr(module, name))
        version = state.workspace.tasks.register(f"{grant_module}:{name}", task_id=f"ceiling.{name}").definition
        assert version.may_default == expected
        assert version.metadata["shepherd.ceiling_provenance"] == provenance
        assert "shepherd.derived_from_callable" not in version.metadata
    assert state.prepared == 5


def test_register_source_records_ceiling_provenance_but_no_callable_origin(registration):
    _expect(registration)
    version = registration.workspace.tasks.register_source(
        task_id="src.only", module="registration_tasks", entrypoint="work", source_text=_SOURCE
    ).definition
    assert version.metadata["shepherd.ceiling_provenance"] == "derived"
    assert "shepherd.derived_from_callable" not in version.metadata
