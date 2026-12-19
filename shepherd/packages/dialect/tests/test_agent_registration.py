"""One registry for inert declarations, exact Python definitions and portable recovery."""

from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
import shepherd as sp
from vcs_core.file_images import capture_file_image
from vcs_core.runtime_api import PreparationCapability, PreparationCleanup, PreparationResult

from shepherd_dialect.host_bootstrap import initialize_workspace
from shepherd_dialect.workspace_control import registration, registration_host
from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.preparation_runtime import BOOTSTRAP, INTERPRETER
from shepherd_dialect.workspace_control.prepared_ingress import TaskRegistrationOutcomeError
from shepherd_dialect.workspace_control.prepared_retention import validate_retained_ledger
from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskVersion
from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
from shepherd_dialect.workspace_control.registration_records import AdmittedRegistration, RegistrationRequest

_SOURCE = "def task() -> int:\r\n    return 42\r\n"
_WORKER = {"module": "tasks", "entrypoint": "task", "source_text": _SOURCE, "task_id": "tasks.task"}


def _spec(text="Read the README."):
    return sp.AgentSpec(name="review", instructions=text, parameters={"repo": sp.May[sp.GitRepo, sp.ReadOnly]})


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("keep me")
    initialize_workspace(root, adopt="worktree")
    return root


@pytest.fixture
def synthetic_worker(monkeypatch):
    """Use inert files and a deterministic observation. Never run submitted Python here."""
    calls = []
    results = {}

    def assemble(root):
        for name in ("runtime/bin", "runtime/lib/python3.12/lib-dynload", "worker", "packages"):
            (root / name).mkdir(parents=True)
        (root / INTERPRETER).write_bytes(b"inert")
        (root / BOOTSTRAP).write_bytes(b"inert")
        return capture_file_image(root)

    def platform():
        return {
            "os": "darwin",
            "arch": "arm64",
            "implementation": "CPython",
            "python_version": "3.12.13",
            "abi": "cpython-312-darwin",
            "system_profile": "macos-cpython312-nochild.v2",
        }

    def prepare(_cap, request, **_kwargs):
        calls.append(request.attempt_id)
        reply = json.dumps(
            {
                "schema": "shepherd.prepared_declaration.v1",
                "contract": {
                    "schema": "shepherd.task_contract.v4",
                    "value_schema": "shepherd.task_value.v1",
                    "parameters": [],
                    "return_type": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"},
                    "docstring": "",
                    "intrinsic_policy": {"may_default": "ReadWrite"},
                },
            }
        ).encode()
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
        return result

    monkeypatch.setattr(registration_host, "assemble_preparation_runtime", assemble)
    monkeypatch.setattr(registration_host, "runtime_platform", platform)
    monkeypatch.setattr(registration, "runtime_platform", platform)
    monkeypatch.setattr("shepherd_dialect.workspace_control._runtime_primer.prime_prepared_runtime", lambda *_: None)
    monkeypatch.setattr(PreparationCapability, "prepare", prepare)
    monkeypatch.setattr(PreparationCapability, "cleanup", lambda *_: PreparationCleanup("clean"))
    monkeypatch.setattr(PreparationCapability, "read_result", lambda _cap, ref: results.get(ref))
    return calls


def test_exact_reuse_across_authoring_forms_and_immutable_updates(project):
    @sp.agent
    def review(repo: sp.May[sp.GitRepo, sp.ReadOnly]) -> None:
        """Read the README."""

    with sp.open(project, backend="copy") as ws:
        before = ws.git_repo()
        first = ws.tasks.register(review)
        world = ws.mg.world_oid()
        assert first.task_ref == ws.tasks.register(_spec()).task_ref == "review@v1"
        assert ws.mg.world_oid() == world
        assert ws.mg.read_selected_binding_revision(TASK_ARTIFACT_BINDING) is None
        assert first.definition.artifact_digest != first.definition.contract.digest
        assert ws.tasks.describe("review")["artifact"] is None
        assert "attestation" not in ws.tasks.describe("review")["task"]
        assert ws.tasks.list()[0].import_path is None
        assert ws.tasks.list()[0].kind == "agent"
        assert ws.git_repo().basis.head == before.basis.head
        with pytest.raises(TaskRegistrationError, match="different definition"):
            ws.tasks.register(_spec("Changed instructions."))
        with pytest.raises(TaskRegistrationError, match="new task name"):
            ws.tasks.register_source(**{**_WORKER, "task_id": "review"})
        with pytest.raises(TaskRegistrationError, match="reserved"):
            ws.tasks.register(sp.AgentSpec(name="_shepherd_propose", instructions="Other", parameters={}))
        assert ws.mg.world_oid() == world
        second = ws.tasks.update("review", _spec("Changed instructions."), base_version="v1")
        assert second.task_ref == "review@v2"
        assert first.definition.status == "superseded"
        assert ws.tasks.get("review") == second.definition
        owner = ws.tasks._registration_preparation
        operations = owner.publication.retained_operations()
        assert len(operations) == 2
        with pytest.raises(TaskRegistrationError, match=r"exact active base version.*review@v2") as refusal:
            ws.tasks.update("review", review, base_version="v1")
        assert not isinstance(refusal.value, TaskRegistrationOutcomeError)
        assert owner.publication.retained_operations() == operations
        assert ws.tasks.get("review") == second.definition
        assert not (project / ".vcscore/prepared-runtime").exists()
        assert not (project / ".vcscore/prepared-registration.json").exists()
    with sp.open(project, backend="copy") as reopened:
        assert reopened.tasks.get("review@v1").contract == review.contract
        assert reopened.tasks.get("review").version == "v2"
        for key in ("artifact", "attestation", "artifact_ref"):
            row = reopened.tasks.get("review").to_json()
            (row if key == "artifact_ref" else row["lock"])[key] = {}
            with pytest.raises(ValueError):
                PreparedTaskVersion.from_json(row)
        raw = reopened.mg.read_selected_binding_revision(TASK_LEDGER_BINDING)
        raw["tasks"]["review"][0]["lock"]["validation"]["observation"] = "exited_zero_and_clean"
        with pytest.raises(ValueError):
            validate_retained_ledger(raw)


@pytest.mark.parametrize("first_agent", [True, False])
def test_mixed_registration_exact_source_reuse_and_target_preservation(
    project, synthetic_worker, first_agent, monkeypatch
):
    source = project.parent / "tasks.py"
    source.write_bytes(_SOURCE.encode())
    monkeypatch.setattr(sys, "path", [str(source.parent)])
    with sp.open(project, backend="copy") as ws:
        if first_agent:
            ws.tasks.register(_spec())
        body = ws.tasks.register_file(source, entrypoint="task")
        artifact = ws.mg.read_selected_binding_revision_with_head(TASK_ARTIFACT_BINDING)
        assert body.task_ref == "tasks.task@v1"
        assert body.definition.kind == "python"
        declaration = ws.tasks.register(_spec())
        assert declaration.definition.kind == "agent"
        assert ws.mg.read_selected_binding_revision_with_head(TASK_ARTIFACT_BINDING).head == artifact.head
        world = ws.mg.world_oid()
        assert ws.tasks.register("tasks:task").task_ref == body.task_ref
        assert ws.tasks.register_source(**_WORKER).task_ref == body.task_ref
        with pytest.raises(TaskRegistrationError, match="different definition"):
            ws.tasks.register_source(**{**_WORKER, "source_text": _SOURCE.replace("\r", "")})
        assert ws.mg.world_oid() == world
        assert len(synthetic_worker) == 1
        owner = ws.tasks._registration_preparation
        assert len(owner.publication.retained_operations()) == 2
        source.write_bytes(_SOURCE.replace("42", "43").encode())
        assert (
            ws.tasks.update_file("tasks.task", source, entrypoint="task", base_version="v1").task_ref == "tasks.task@v2"
        )
        assert ws.tasks._registration_preparation is owner
        world = ws.mg.world_oid()
    with sp.open(project, backend="copy") as ws:
        assert ws.tasks.register(_spec()).task_ref == "review@v1"
        assert ws.tasks.register_file(source, entrypoint="task").task_ref == "tasks.task@v2"
        assert len(synthetic_worker) == 2
        assert ws.mg.world_oid() == world


def test_busy_registration_identifies_existing_cleanup_without_admitting_another(
    project, synthetic_worker, monkeypatch
):
    def stop(*_args):
        raise OSError("interrupted after staging")

    with sp.open(project, backend="copy") as ws:
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationPreparationOwner, "_capability", stop)
            with pytest.raises(TaskRegistrationOutcomeError, match="cleanup pending") as failure:
                ws.tasks.register_source(**_WORKER)
        ref = failure.value.operation_ref
        owner = ws.tasks._registration_preparation
        operations = owner.publication.retained_operations()
        assert [op.operation_ref for op in operations] == [ref]
        with pytest.raises(TaskRegistrationError, match="cleanup") as blocked:
            ws.tasks.register(_spec())
        assert not isinstance(blocked.value, TaskRegistrationOutcomeError)
        assert f"ws.tasks.resume_registration({ref!r})" in str(blocked.value)
        assert owner.publication.retained_operations() == operations
        assert not ws.tasks.resume_registration(ref).to_json()["cleanup_pending"]
        assert ws.tasks.register(_spec()).task_ref == "review@v1"


@pytest.mark.parametrize("inspectable", [True, False])
def test_lost_submit_reply_retains_exact_identity_even_when_journal_scan_fails(project, monkeypatch, inspectable):
    def unavailable(*_args, **_kwargs):
        raise OSError("journal unavailable")

    with sp.open(project, backend="copy") as ws:
        owner = ws.tasks._prepared_owner(require_runtime=False, new_declaration=True)
        begin = owner.publication.begin

        def lost_reply(*args, **kwargs):
            begin(*args, **kwargs)
            if not inspectable:
                fault.setattr(owner.publication, "retained_operations", unavailable)
                fault.setattr(owner, "inspect", unavailable)
            raise ValueError("lost admission reply")

        with monkeypatch.context() as fault:
            fault.setattr(owner.publication, "begin", lost_reply)
            outcome = "pending" if inspectable else "unobserved"
            with pytest.raises(TaskRegistrationOutcomeError, match=f"{outcome}.*inspect or resume") as failure:
                ws.tasks.register(_spec())
        ref = failure.value.operation_ref
        assert str(failure.value.__cause__) == "lost admission reply"
        assert [op.operation_ref for op in owner.publication.retained_operations()] == [ref]
        assert ws.tasks.resume_registration(ref).to_json()["outcome"] == "published"
        assert ws.tasks.get("review").version == "v1"


@pytest.mark.parametrize("interrupt", ["admission", "staged", "reply"])
def test_reopen_declaration_publication_by_exact_operation(project, monkeypatch, interrupt):
    publish = RegistrationPreparationOwner.publish_candidate

    def stop(owner, ref):
        if interrupt == "reply":
            publish(owner, ref)
        raise OSError("interrupted registration")

    with sp.open(project, backend="copy") as ws:
        method = "prepare_candidate" if interrupt == "admission" else "publish_candidate"
        monkeypatch.setattr(RegistrationPreparationOwner, method, stop)
        with pytest.raises(TaskRegistrationOutcomeError) as failure:
            ws.tasks.register(_spec())
        ref = failure.value.operation_ref
        owner = ws.tasks._registration_preparation
        admitted = owner._admitted(ref)
        assert admitted.to_json()["bootstrap"] is None
        invalid = admitted.to_json()
        invalid["bootstrap"] = {}
        with pytest.raises(ValueError, match="bootstrap"):
            AdmittedRegistration.from_json(invalid)
        request = admitted.request.to_json()
        request["metadata"] = {"changed": True}
        with pytest.raises(ValueError, match="reused"):
            owner.submit(RegistrationRequest.from_json(request))
    child = """
import sys
import shepherd as sp
with sp.open(".", backend="copy") as ws:
    ref=sys.argv[1]
    assert ws.tasks.inspect_registration(ref).to_json()["outcome"] == sys.argv[2]
    assert ws.tasks.resume_registration(ref).to_json()["outcome"]=="published"
    world=ws.mg.world_oid()
    assert ws.tasks.resume_registration(ref).to_json()["outcome"]=="published"
    assert ws.tasks.cancel_registration(ref).to_json()["outcome"]=="published"
    assert ws.mg.world_oid()==world
    assert ws.tasks.get("review").version=="v1"
"""
    subprocess.run(
        [sys.executable, "-I", "-c", child, ref, "published" if interrupt == "reply" else "pending"],
        cwd=project,
        check=True,
        timeout=60,
    )


@pytest.mark.parametrize("staged", [False, True])
def test_portable_python_cancellation_preserves_cleanup_and_agent_history(
    project, synthetic_worker, monkeypatch, staged
):
    refs = []

    def stop(_owner, ref, *_args, **_kwargs):
        refs.append(ref)
        raise KeyboardInterrupt

    with sp.open(project, backend="copy") as ws:
        ws.tasks.register(_spec())
        before = ws.mg.world_oid()
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationPreparationOwner, "_capability" if staged else "prepare_candidate", stop)
            with pytest.raises(KeyboardInterrupt):
                ws.tasks.register_source(**_WORKER)
    ref = refs[0]
    root = project / ".vcscore"
    config = root / "prepared-registration.json"
    runtime = root / "prepared-runtime"
    config.rename(project.parent / "authority")
    runtime.rename(project.parent / "runtime")
    child = """
import sys
import shepherd as sp
with sp.open(".",backend="copy") as ws:
    ref=sys.argv[1]
    assert ws.tasks.inspect_registration(ref).to_json()["outcome"] in {"pending","recovery_required"}
    try:
        ws.tasks.resume_registration(ref)
    except PermissionError:
        pass
    else:
        raise AssertionError("recovered Python without authority")
    for _ in range(2):
        receipt=ws.tasks.cancel_registration(ref).to_json()
        assert receipt["outcome"]=="cancelled"
        assert receipt["cleanup_pending"] == (sys.argv[2]=="True")
    assert ws.tasks.get("review").version=="v1" and ws.tasks.get("tasks.task") is None
    assert ws.mg.world_oid()==sys.argv[3]
"""
    subprocess.run([sys.executable, "-I", "-c", child, ref, str(staged), before], cwd=project, check=True, timeout=60)
    assert not runtime.exists()
    assert not config.exists()
    assert not synthetic_worker
    (project.parent / "authority").rename(config)
    (project.parent / "runtime").rename(runtime)
    with sp.open(project, backend="copy") as ws:
        assert ws.tasks.resume_registration(ref).to_json()["cleanup_pending"] is False
        assert ws.tasks.resume_registration(ref).to_json()["outcome"] == "cancelled"
        assert ws.tasks.register_source(**_WORKER).task_ref == "tasks.task@v1"
        assert ws.tasks.register(_spec()).task_ref == "review@v1"
        assert len(synthetic_worker) == 1


@pytest.mark.parametrize("different", [False, True])
def test_concurrent_creates_share_one_version(project, different):
    with sp.open(project, backend="copy") as ws:

        def submit(spec):
            try:
                return ws.tasks.register(spec).task_ref
            except TaskRegistrationError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, [_spec(), _spec("Alternative") if different else _spec()]))
        assert sorted(results) == (["conflict", "review@v1"] if different else ["review@v1", "review@v1"])
        assert len(ws.tasks.list()) == 1


def test_unconfigured_runtime_never_adopted_on_its_own_evidence(project, synthetic_worker):
    root = project / ".vcscore"
    runtime = root / "prepared-runtime"
    runtime.mkdir()
    (runtime / "unowned").write_text("keep")
    with sp.open(project, backend="copy") as ws:
        with pytest.raises(PermissionError, match="unconfigured registration runtime"):
            ws.tasks.register_source(**_WORKER)
        assert not (root / "prepared-registration.json").exists()
        assert (runtime / "unowned").read_text() == "keep"
        assert not synthetic_worker
        assert ws.tasks.register(_spec()).task_ref == "review@v1"


def test_publication_owner_refuses_writer_replacement_and_missing_context(project):
    from shepherd_dialect.workspace_control.agent_spec import writer_spec

    with sp.open(project, backend="copy") as ws:
        spec = writer_spec()
        with pytest.raises(TaskRegistrationError, match="reserved"):
            ws.tasks.register(spec)
        handle = ws.tasks._register_writer(spec)
        world = ws.mg.world_oid()
        assert ws.tasks._register_writer(spec).task_ref == handle.task_ref == "_shepherd_propose@v1"
        with pytest.raises(TaskRegistrationError, match="reserved"):
            ws.tasks.update(spec.name, spec, base_version="v1")
        owner = ws.tasks._registration_preparation
        (published,) = owner.publication.retained_operations()
        prior = owner._admitted(published.operation_ref).request.to_json()
        changed = {**prior, "operation_id": "attempt", "expected_world_oid": world}
        changed["contract"]["docstring"] = "Altered"
        with pytest.raises(ValueError, match="reserved"):
            owner.submit(RegistrationRequest.from_json(changed))
        assert ws.mg.world_oid() == world
    context = project / ".vcscore/prepared-registration-control/context.json"
    context.rename(project.parent / "missing")
    with sp.open(project, backend="copy") as ws, pytest.raises(ValueError, match="ownership context"):
        ws.tasks.inspect_registration(published.operation_ref)
    assert not context.exists()


def test_file_capture_is_bounded_and_refuses_aliases_before_provisioning(project):
    source = project.parent / "generated.py"
    link = project.parent / "alias.py"
    source.write_bytes(b"\xff")
    link.symlink_to(source)
    with sp.open(project, backend="copy") as ws:
        for path in (source, link, project.parent / "missing.py", project.parent / "a.b.py"):
            with pytest.raises(TaskRegistrationError):
                ws.tasks.register_file(path, entrypoint="run")
        with source.open("wb") as stream:
            stream.truncate(4 * 1024 * 1024 + 1)
        with pytest.raises(TaskRegistrationError, match="4 MiB"):
            ws.tasks.register_file(source, entrypoint="run")
        assert not (project / ".vcscore/prepared-runtime").exists()
        assert ws.tasks.list() == ()


@pytest.mark.parametrize("action", ["cancel", "resume"])
@pytest.mark.parametrize("prepared", [False, True])
def test_registration_after_managed_checkout_loss(tmp_path, monkeypatch, synthetic_worker, action, prepared):
    """Only the exact staged registration may complete after loss. Never launch it again."""
    import shutil

    from vcs_core.runtime_api import detached_core

    from shepherd_dialect.workspace_control.registration_host import registration_blockers, repair_registration

    def stop(_owner, _ref):
        raise OSError("after staging")

    project = tmp_path / "old"
    project.mkdir()
    initialize_workspace(project, adopt="worktree", init_git=True, require_git=True)
    with sp.open(project, backend="copy") as ws:
        identifier = ws.ref.id
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationPreparationOwner, "publish_candidate", stop)
            with pytest.raises(TaskRegistrationOutcomeError) as failure:
                if prepared:
                    ws.tasks.register_source(**_WORKER)
                else:
                    ws.tasks.register(_spec())
        ref = failure.value.operation_ref
    calls = list(synthetic_worker)
    shutil.rmtree(project)
    with sp.ShepherdWorkspace._inspection(detached_core(identifier, substrates=[])) as view:
        assert registration_blockers(view.mg) == [ref]
        assert view.tasks.inspect_registration(ref).to_json()["operation_ref"] == ref
    with pytest.raises(ValueError, match="unknown registration"):
        repair_registration(identifier, ref[:-1], action=action)
    receipt = repair_registration(identifier, ref, action=action)
    assert receipt.to_json()["outcome"] == ("published" if action == "resume" else "cancelled")
    assert not receipt.to_json()["cleanup_pending"]
    assert repair_registration(identifier, ref, action=action) == receipt
    with sp.ShepherdWorkspace._inspection(detached_core(identifier, substrates=[])) as view:
        assert registration_blockers(view.mg) == []
        assert view.tasks.inspect_registration(ref) == receipt
        assert len(view.tasks.list()) == int(action == "resume")
    assert synthetic_worker == calls
    assert not project.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_registration_configuration_retry_preserves_context(project, synthetic_worker, monkeypatch, committed):
    """Retry from a surviving runtime with or without the synchronized configuration."""
    from vcs_core.runtime_api import RegistrationControl

    publish = RegistrationControl.publish

    def stop(control, payload):
        if committed:
            publish(control, payload)
        raise OSError("configuration interrupted")

    with sp.open(project, backend="copy") as ws:
        ws.tasks.register(_spec())
        context = ws.tasks._registration_preparation.publication.context_id
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationControl, "publish", stop)
            with pytest.raises(OSError, match="configuration interrupted"):
                ws.tasks.register_source(**_WORKER)
        assert ws.tasks.get("tasks.task") is None
        assert not synthetic_worker
    with sp.open(project, backend="copy") as ws:
        task = ws.tasks.register_source(**_WORKER)
        assert task.task_ref == "tasks.task@v1"
        owner = ws.tasks._registration_preparation
        assert owner.publication.context_id == context
        assert len(owner.publication.retained_operations()) == 2
        assert len(synthetic_worker) == 1


def test_detached_unprepared_source_cannot_launch_a_worker(tmp_path, synthetic_worker, monkeypatch):
    """An interrupted admission alone never authorizes new execution after loss."""
    import shutil

    from shepherd_dialect.workspace_control.registration_host import repair_registration

    def stop(_owner, _ref):
        raise OSError("stop before worker acquisition")

    project = tmp_path / "generated"
    project.mkdir()
    initialize_workspace(project, adopt="worktree", init_git=True, require_git=True)
    with sp.open(project, backend="copy") as ws:
        identifier = ws.ref.id
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationPreparationOwner, "prepare_candidate", stop)
            with pytest.raises(TaskRegistrationOutcomeError) as failure:
                ws.tasks.register_source(**_WORKER)
        ref = failure.value.operation_ref
    shutil.rmtree(project)
    with pytest.raises(ValueError, match="Python preparation did not complete"):
        repair_registration(identifier, ref, action="resume")
    assert not synthetic_worker
    assert repair_registration(identifier, ref, action="cancel").to_json()["outcome"] == "cancelled"
    assert not synthetic_worker
