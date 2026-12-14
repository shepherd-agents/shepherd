from __future__ import annotations

import json
import os
import shutil
import signal
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from vcs_core import FilesystemSubstrate, MarkerSubstrate, Store, VcsCore, build_builtin_substrate_context
from vcs_core.file_images import FileImageManifest, FileImageRef, capture_file_image
from vcs_core.runtime_api import (
    BindingPublicationPolicy,
    BindingSnapshot,
    PreparationBootstrapPolicy,
    PreparationCapability,
    PreparationCleanup,
    PreparationLimits,
    PreparationResult,
)
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.spi import ExecutionCapability

from shepherd_dialect.provider_runtime import ExecutionProviderResult
from shepherd_dialect.run_driver import ShepherdRunDriver
from shepherd_dialect.workspace_control import prepared_execution, prepared_ingress, runtime_provider
from shepherd_dialect.workspace_control._confined_task_executor import ConfinedTaskExecutionError
from shepherd_dialect.workspace_control.drivers import (
    ShepherdRunLedgerDriver,
    ShepherdTaskArtifactDriver,
    ShepherdTaskLedgerDriver,
    mint_ledger_write_authority,
)
from shepherd_dialect.workspace_control.errors import RunStartError, TaskRegistrationError
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.preparation_runtime import BOOTSTRAP, IMPORT_PATHS, INTERPRETER
from shepherd_dialect.workspace_control.prepared_ingress import TaskRegistrationOutcomeError
from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
from shepherd_dialect.workspace_control.registration_host import load_registration_host
from shepherd_dialect.workspace_control.registration_records import (
    CEILING_INTENT_DERIVE,
    CEILING_PROVENANCE_METADATA_KEY,
    DERIVED_FROM_CALLABLE_METADATA_KEY,
)
from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace

COMMANDS = ((TASK_ARTIFACT_BINDING, "put"), (TASK_LEDGER_BINDING, "publish"))
SYNTHETIC_PLATFORM = {
    "os": "darwin",
    "arch": "arm64",
    "implementation": "CPython",
    "python_version": "3.12.13",
    "abi": "cpython-312-darwin",
    "system_profile": "macos-cpython312-nochild.v2",
}


def _workspace(tmp_path, monkeypatch, contract, *, baseline=True):
    runtime_root = tmp_path / "runtime-image"
    for path in ("runtime/bin", "worker", "packages", "runtime/lib/python3.12/lib-dynload"):
        (runtime_root / path).mkdir(parents=True, exist_ok=True)
    (runtime_root / INTERPRETER).write_bytes(b"fixture")
    (runtime_root / BOOTSTRAP).write_text("raise RuntimeError('fixture')")
    runtime = capture_file_image(runtime_root)
    limits = PreparationLimits()
    root = tmp_path / "workspace"
    root.mkdir()
    bootstrap = PreparationBootstrapPolicy(
        root / ".vcscore/prepared-registration-control",
        FileImageRef(**runtime.manifest.ref.to_json()),
        TASK_ARTIFACT_BINDING,
        INTERPRETER,
        BOOTSTRAP,
        IMPORT_PATHS,
        limits=limits,
        profile=SYNTHETIC_PLATFORM["system_profile"],
    )
    publication = BindingPublicationPolicy(bootstrap.control_root, COMMANDS)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store=store, workspace=root, config={"backend": "copy"})
    core = VcsCore(
        str(root),
        substrates=[
            MarkerSubstrate(context),
            FilesystemSubstrate(context),
            TaskTraceSubstrateDriver(),
            ShepherdTaskLedgerDriver(),
            ShepherdTaskArtifactDriver(),
            ShepherdRunLedgerDriver(),
            ShepherdRunDriver(),
        ],
        store=store,
        publication_policy=publication,
        preparation_bootstrap_policy=bootstrap,
    )
    core.activate()
    if baseline:
        core.exec("filesystem", "write", scope=core.ground, path="base.txt", content=b"base\n")
    shutil.copytree(runtime_root, root / ".vcscore/prepared-runtime")
    (root / ".vcscore/prepared-registration.json").write_text(
        json.dumps(
            {
                "schema": "shepherd.registration_host.v1",
                "runtime_image": runtime.manifest.ref.to_json(),
                "profile": SYNTHETIC_PLATFORM["system_profile"],
                "limits": asdict(limits),
            }
        )
    )
    workspace = ShepherdWorkspace(core, workspace_path=root, registration_host=load_registration_host(root))
    RegistrationPreparationOwner(
        workspace.tasks,
        publication=publication,
        bootstrap=bootstrap,
        runtime=runtime,
        ledger_authority=mint_ledger_write_authority(),
    )
    declaration = json.dumps({"schema": "shepherd.prepared_declaration.v1", "contract": contract}).encode()
    results = {}

    def prepare(_cap, request, **_kwargs):
        result = PreparationResult(
            request.attempt_id,
            request.digest,
            "exited",
            0,
            declaration,
            b"",
            len(declaration),
            0,
            1,
            PreparationCleanup("clean"),
            request.residue_ref,
            profile=request.profile,
        )
        results[request.residue_ref] = result
        return result

    monkeypatch.setattr(PreparationCapability, "prepare", prepare)
    # This component fixture captures inert bytes and replaces the worker; it
    # cannot perform the production primer's executable import probe.
    monkeypatch.setattr(
        "shepherd_dialect.workspace_control._runtime_primer.prime_prepared_runtime", lambda _root, _profile: None
    )
    monkeypatch.setattr(PreparationCapability, "read_result", lambda _cap, ref: results.get(ref))
    monkeypatch.setattr(PreparationCapability, "cleanup", lambda _cap, _ref: PreparationCleanup("clean"))
    monkeypatch.setattr("shepherd_dialect.workspace_control.registration.runtime_platform", lambda: SYNTHETIC_PLATFORM)
    return workspace


def _readonly_repository_contract():
    annotation = {
        "schema": "shepherd.type_node.v3",
        "kind": "annotated",
        "args": [{"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "shepherd.GitRepo"}],
        "metadata": [{"kind": "gitrepo_grant", "profile": "readonly"}],
    }
    return {
        "schema": "shepherd.task_contract.v4",
        "value_schema": "shepherd.task_value.v1",
        "parameters": [
            {
                "name": "repo",
                "kind": "positional_or_keyword",
                "annotation": annotation,
                "has_default": False,
                "grant": {
                    "schema": "shepherd.workspace-control.gitrepo-grant.v1",
                    "grant_ref": "signature:repo",
                    "clauses": [{"binding_ref": "workspace", "mutates": False}],
                },
            }
        ],
        "return_type": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.str"},
        "docstring": "",
        "intrinsic_policy": {"may_default": "ReadOnly"},
    }


def test_admitted_prompt_source_keeps_exact_version_after_selector_moves(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    source_v1 = "raise RuntimeError('HOST_IMPORT_FORBIDDEN')\ndef work(repo) -> str: return 'v1'\n"
    try:
        version = workspace.tasks.register_source(
            task_id="review", module="review_task", entrypoint="work", source_text=source_v1
        )
        workspace.tasks.update_source(
            "review",
            base_version=version.version,
            module="review_task",
            entrypoint="work",
            source_text=source_v1.replace("'v1'", "'v2'"),
        )
        with prepared_execution.admit_selected_task(
            workspace.mg,
            "review",
            version.version,
            expected_lock=version.lock,
            expected_platform=SYNTHETIC_PLATFORM,
        ) as admission:
            assert admission.source_files() == (("task/review_task.py", source_v1),)
        with pytest.raises(ValueError, match="closed"):
            admission.source_files()
        with pytest.raises(ValueError, match="differs from the resolved lock"):
            prepared_execution.admit_selected_task(
                workspace.mg, "review", expected_lock=version.lock, expected_platform=SYNTHETIC_PLATFORM
            )
    finally:
        workspace.close()


def _register_review_source(workspace, source="def work(repo) -> str: return 'v1'\n"):
    return workspace.tasks.register_source(
        task_id="review", module="review_task", entrypoint="work", source_text=source
    )


def _admit_review(workspace, version):
    return prepared_execution.admit_selected_task(
        workspace.mg, "review", version.version, expected_lock=version.lock, expected_platform=SYNTHETIC_PLATFORM
    )


def _inject_source_read_fault(monkeypatch, fault):
    """Corrupt the task module in every materialization that contains it; return their roots.

    Capture always writes UTF-8 ``task/<module>.py``, so these states arise only after admission.
    """
    roots = []
    materialize = BindingSnapshot.materialize_images

    @contextmanager
    def faulty(snapshot, binding, images):
        with materialize(snapshot, binding, images) as root:
            roots.append(root)
            module = root / "task/review_task.py"
            if module.exists():
                module.chmod(0o600)
                if fault == "changed":
                    changed = module.read_bytes().replace(b"v1", b"v2")
                    assert changed != module.read_bytes()
                    module.write_bytes(changed)
                elif fault == "undecodable":
                    module.write_bytes(b"\xff\xfe not UTF-8\n")
                else:
                    module.unlink()
            yield root

    monkeypatch.setattr(BindingSnapshot, "materialize_images", faulty)
    return roots


def test_admitted_source_materializes_only_the_task_image(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    requested = []
    materialize = BindingSnapshot.materialize_images

    def recorded(snapshot, binding, images):
        requested.append((binding, tuple(images)))
        return materialize(snapshot, binding, images)

    try:
        version = _register_review_source(workspace)
        with _admit_review(workspace, version) as admission, monkeypatch.context() as patch:
            patch.setattr(BindingSnapshot, "materialize_images", recorded)
            assert admission.source_files() == (("task/review_task.py", "def work(repo) -> str: return 'v1'\n"),)
            assert requested == [(TASK_ARTIFACT_BINDING, (admission.task_image,))]
            with admission.materialized_split() as (runtime, root):
                assert (root / "task/review_task.py").read_text(
                    encoding="utf-8"
                ) == "def work(repo) -> str: return 'v1'\n"
                # A run reads the runtime from the shared cache, never from its private task root.
                assert (runtime.root / "packages").is_dir()
                assert not (root / "packages").exists()
            assert requested == [(TASK_ARTIFACT_BINDING, (admission.task_image,))]
    finally:
        workspace.close()


def test_admitted_source_refuses_module_absent_from_task_manifest(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    entries = FileImageManifest.entries
    try:
        version = _register_review_source(workspace)
        with _admit_review(workspace, version) as admission, monkeypatch.context() as patch:
            patch.setattr(
                FileImageManifest,
                "entries",
                lambda manifest: [entry for entry in entries(manifest) if entry["path"] != "task/review_task.py"],
            )
            with pytest.raises(ValueError, match="absent from its admitted image"):
                admission.source_files()
    finally:
        workspace.close()


@pytest.mark.parametrize("fault", ["undecodable", "missing"])
def test_admitted_source_refuses_unreadable_module_and_removes_materialization(tmp_path, monkeypatch, fault):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    try:
        version = _register_review_source(workspace)
        with _admit_review(workspace, version) as admission:
            with monkeypatch.context() as patch:
                roots = _inject_source_read_fault(patch, fault)
                with pytest.raises(ValueError, match="not readable UTF-8 source"):
                    admission.source_files()
            assert len(roots) == 1
            assert not roots[0].exists()
            assert admission.source_files()[0][1] == "def work(repo) -> str: return 'v1'\n"
    finally:
        workspace.close()


def _claude_fake_transport_workspace(tmp_path, monkeypatch):
    contract = _readonly_repository_contract()
    contract["parameters"][0]["annotation"]["metadata"][0]["profile"] = "readwrite"
    contract["parameters"][0]["grant"]["clauses"][0]["mutates"] = True
    contract["intrinsic_policy"]["may_default"] = "ReadWrite"
    workspace = _workspace(tmp_path, monkeypatch, contract)
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    monkeypatch.setattr(prepared_execution, "runtime_platform", lambda: SYNTHETIC_PLATFORM)
    calls = {"prompts": [], "launches": 0}

    def launch(execution, _command, _confinement):
        calls["launches"] += 1
        Path(execution.working_path, "index.html").write_text("<h1>selected</h1>", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class Transport:
        def __init__(self, invocation):
            calls["prompts"].append(invocation.prompt)
            self.provider_id = invocation.provider_id

        def execute(self, _body, _stack, _context, _args, *, execution, confinement):
            result = execution.launch_confined(["synthetic-claude"], confinement)
            assert result.returncode == 0
            return ExecutionProviderResult(outcome={"status": "ok", "artifact_path": "index.html"})

    monkeypatch.setattr(ExecutionCapability, "launch_confined", launch)
    monkeypatch.setattr(runtime_provider, "_WORKSPACE_RUNTIME_PROVIDER_TRANSPORTS", SimpleNamespace(claude=Transport))
    return workspace, calls


def _run_review_with_claude(workspace, task_ref="review"):
    return workspace.run(
        task_ref,
        repo=workspace.git_repo(),
        placement="jail",
        runtime={"provider": "claude"},
        args={"output_path": "index.html"},
    )


def test_claude_source_read_fault_fails_run_before_transport(tmp_path, monkeypatch):
    workspace, calls = _claude_fake_transport_workspace(tmp_path, monkeypatch)
    admissions_closed = []
    close = prepared_execution.ExecutableTaskAdmission.close

    def close_observed(admission):
        close(admission)
        admissions_closed.append(True)

    monkeypatch.setattr(prepared_execution.ExecutableTaskAdmission, "close", close_observed)
    try:
        _register_review_source(workspace)
        with monkeypatch.context() as patch:
            roots = _inject_source_read_fault(patch, "undecodable")
            with pytest.raises(RunStartError, match="not readable UTF-8 source"):
                _run_review_with_claude(workspace)
        failed = workspace.runs.show("@latest")
        assert failed is not None
        assert failed.status == "failed"
        assert failed.error == {"type": "ValueError", "message": "selected task module is not readable UTF-8 source"}
        assert failed.terminalization.world_disposition == "discarded"
        assert failed.terminalization.output_publication_status == "not_applicable"
        assert failed.outputs == {}
        assert failed.task_executions == ()
        assert calls == {"prompts": [], "launches": 0}
        assert admissions_closed == [True]
        assert len(roots) == 1
        assert not roots[0].exists()
        assert workspace.mg.list_orphaned_operations() == ()

        recovered = _run_review_with_claude(workspace)
        assert recovered.output().read_text("index.html") == "<h1>selected</h1>"
        assert len(calls["prompts"]) == 1
        assert "def work(repo) -> str: return 'v1'" in calls["prompts"][0]
    finally:
        workspace.close()


def test_claude_uses_selected_admitted_source_after_selector_moves(tmp_path, monkeypatch):
    workspace, calls = _claude_fake_transport_workspace(tmp_path, monkeypatch)
    source_v1 = "raise RuntimeError('HOST_IMPORT_FORBIDDEN')\ndef work(repo) -> str: return 'v1'\n"
    try:
        version = _register_review_source(workspace, source_v1)
        workspace.tasks.update_source(
            "review",
            base_version=version.version,
            module="review_task",
            entrypoint="work",
            source_text=source_v1.replace("'v1'", "'v2'"),
        )
        run = _run_review_with_claude(workspace, f"review@{version.version}")
        assert run.output().read_text("index.html") == "<h1>selected</h1>"
        (prompt,) = calls["prompts"]
        assert source_v1 in prompt
        assert "return 'v2'" not in prompt
        assert "(no source text available)" not in prompt
    finally:
        workspace.close()


def _interrupt_prepared_run_at_launch(tmp_path, monkeypatch):
    contract = _readonly_repository_contract()
    contract["parameters"][0]["annotation"]["metadata"][0]["profile"] = "readwrite"
    contract["parameters"][0]["grant"]["clauses"][0]["mutates"] = True
    contract["intrinsic_policy"]["may_default"] = "ReadWrite"
    workspace = _workspace(tmp_path, monkeypatch, contract)
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    monkeypatch.setattr(prepared_execution, "runtime_platform", lambda: SYNTHETIC_PLATFORM)
    admission_closed = []
    original_close = prepared_execution.ExecutableTaskAdmission.close

    def close_observed(admission):
        original_close(admission)
        admission_closed.append(True)

    def interrupt(_execution, _command, _confinement, **_kwargs):
        if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.SIG_IGN, None):
            raise RuntimeError("host SIGTERM conversion is not installed")
        os.kill(os.getpid(), signal.SIGTERM)
        raise RuntimeError("host SIGTERM did not interrupt launch")

    monkeypatch.setattr(prepared_execution.ExecutableTaskAdmission, "close", close_observed)
    monkeypatch.setattr(ExecutionCapability, "launch_confined", interrupt)
    try:
        workspace.tasks.register_source(
            task_id="review",
            module="review_task",
            entrypoint="work",
            source_text="def work(repo) -> str: return 'unreachable'\n",
        )
        with pytest.raises(KeyboardInterrupt):
            workspace.run("review", repo=workspace.git_repo(), placement="jail")
        return workspace, workspace.runs.show("@latest"), admission_closed
    except BaseException:
        workspace.close()
        raise


def test_prepared_host_interrupt_releases_admission_and_allows_next_run(tmp_path, monkeypatch):
    workspace, interrupted, admission_closed = _interrupt_prepared_run_at_launch(tmp_path, monkeypatch)
    try:
        assert interrupted is not None
        assert admission_closed
        assert workspace.mg.list_orphaned_operations() == ()
        followup = workspace.run(
            "review", repo=workspace.git_repo(), placement="advisory", runtime={"provider": "static"}
        )
        assert followup.status == "retained"
    finally:
        workspace.close()


def test_public_prepared_registration_query_restart_and_value_run(tmp_path, monkeypatch):
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    contract = {
        "schema": "shepherd.task_contract.v4",
        "value_schema": "shepherd.task_value.v1",
        "parameters": [
            {
                "name": "value",
                "kind": "positional_or_keyword",
                "annotation": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"},
                "has_default": False,
            }
        ],
        "return_type": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"},
        "docstring": "",
        "intrinsic_policy": {"may_default": "ReadWrite"},
    }
    workspace = _workspace(tmp_path, monkeypatch, contract)
    launched = {}

    class Admission(AbstractContextManager):
        def __exit__(self, *_exc):
            self.close()

        def close(self):
            launched["closed"] = True

    class Provider:
        provider_id = "workspace-control-prepared-task"

        def __init__(self, admission, kwargs, binding_authorities, launch_metadata=None):
            launched["kwargs"] = kwargs
            launched["authorities"] = binding_authorities
            self.launch_metadata = launch_metadata
            self.admission = admission

        def execute(self, _body, _stack, _context, _args, *, execution=None, confinement=None):
            launched["writable_roots"] = confinement.writable_roots
            if self.launch_metadata is not None:
                self.launch_metadata["runtime_provider"] = "prepared"
            return {"status": "ok", "provider": self.provider_id, "result": launched["kwargs"]["value"] + 1}

    monkeypatch.setattr(prepared_execution, "admit_selected_task", lambda *_args, **_kwargs: Admission())
    monkeypatch.setattr(prepared_execution, "PreparedRootTaskProvider", Provider)
    try:
        version = workspace.tasks.register_source(
            task_id="work",
            module="work",
            source_text="def work(value: int) -> int: return value + 1\n",
            entrypoint="work",
        )
        assert version.task_id == "work"
        assert version.metadata[CEILING_PROVENANCE_METADATA_KEY] == "default"
        assert workspace.tasks.get("work").lock.canonical_bytes == version.lock.canonical_bytes
        assert workspace.tasks.resolve("work").canonical_bytes == version.lock.canonical_bytes
        assert workspace.tasks.list()[0].import_path == "work:work"
        run = workspace.run("work", args={"value": 4}, placement="jail")
        assert run.status == "retained"
        assert launched == {
            "kwargs": {"value": 4},
            "authorities": (),
            "writable_roots": (),
            "closed": True,
        }
        assert run.record.task_resolutions[0].task_lock.canonical_bytes == version.lock.canonical_bytes
        assert run.record.task_executions[0].task_lock.canonical_bytes == version.lock.canonical_bytes
    finally:
        workspace.close()
    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        assert reopened.tasks.get("work").lock.canonical_bytes == version.lock.canonical_bytes
        assert (
            reopened.runs.show(run.run_ref).task_resolutions[0].task_lock.canonical_bytes
            == version.lock.canonical_bytes
        )


def test_public_prepared_readonly_repo_grant_reaches_execution_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    observed = {}

    class Admission(AbstractContextManager):
        def __exit__(self, *_exc):
            self.close()

        def close(self):
            pass

    class Provider:
        provider_id = "workspace-control-prepared-task"

        def __init__(self, admission, kwargs, binding_authorities, launch_metadata=None):
            del admission, kwargs
            observed["authorities"] = binding_authorities
            self.launch_metadata = launch_metadata

        def execute(self, _body, _stack, _context, _args, *, execution=None, confinement=None):
            observed["writable_roots"] = confinement.writable_roots
            if self.launch_metadata is not None:
                self.launch_metadata["runtime_provider"] = "prepared"
            return {"status": "ok", "provider": self.provider_id, "result": "base\n"}

    monkeypatch.setattr(prepared_execution, "admit_selected_task", lambda *_args, **_kwargs: Admission())
    monkeypatch.setattr(prepared_execution, "PreparedRootTaskProvider", Provider)
    try:
        version = workspace.tasks.register_source(
            task_id="read",
            module="work",
            source_text="def work(repo): return repo.read('base.txt').decode()\n",
            entrypoint="work",
            may_default="ReadOnly",
        )
        assert version.metadata[CEILING_PROVENANCE_METADATA_KEY] == "explicit"
        run = workspace.run("read", repo=workspace.git_repo(), placement="jail")
        assert run.status == "retained"
        assert len(observed["authorities"]) == 1
        assert observed["authorities"][0].param == "repo"
        assert observed["authorities"][0].authority == "readonly"
        assert observed["writable_roots"] == ()
    finally:
        workspace.close()


def test_prepared_provider_prelaunch_refusal_records_failed_run_without_output(tmp_path, monkeypatch):
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    closed = []

    class Admission(AbstractContextManager):
        def __exit__(self, *_exc):
            closed.append(True)

    class Provider:
        provider_id = "workspace-control-prepared-task"

        def __init__(self, admission, kwargs, binding_authorities, launch_metadata=None):
            del admission, kwargs, binding_authorities, launch_metadata

        def execute(self, _body, _stack, _context, _args, *, execution=None, confinement=None):
            del execution, confinement
            raise ConfinedTaskExecutionError.prelaunch(ValueError("prepared bound root escapes working path"))

    monkeypatch.setattr(prepared_execution, "admit_selected_task", lambda *_args, **_kwargs: Admission())
    monkeypatch.setattr(prepared_execution, "PreparedRootTaskProvider", Provider)
    try:
        workspace.tasks.register_source(
            task_id="read",
            module="work",
            source_text="def work(repo): return 'unreachable'\n",
            entrypoint="work",
            may_default="ReadOnly",
        )
        with pytest.raises(RunStartError, match="prepared bound root escapes working path"):
            workspace.run("read", repo=workspace.git_repo(), placement="jail")
        record = workspace.runs.show("@latest")
        assert record is not None
        assert record.status == "failed"
        assert record.outputs == {}
        assert record.task_executions[0].executor_kind == "confined_process"
        assert record.launch_context.settlement_policy is not None
        enforcement = record.launch_context.settlement_policy["execution_enforcement"]
        assert enforcement["prelaunch_refusal"] == {
            "type": "ValueError",
            "message": "prepared bound root escapes working path",
        }
        assert closed == [True]
    finally:
        workspace.close()


def test_derived_ceiling_survives_coordinator_reconstruction_before_publication(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    original_owner = workspace.tasks._registration_preparation
    assert isinstance(original_owner, RegistrationPreparationOwner)

    def interrupted_before_publication(_owner, _reference):
        raise OSError("coordinator interrupted before publication")

    with workspace:
        with monkeypatch.context() as fault:
            fault.setattr(RegistrationPreparationOwner, "publish_candidate", interrupted_before_publication)
            with pytest.raises(TaskRegistrationOutcomeError) as failure:
                workspace.tasks.register_source(
                    task_id="read",
                    module="work",
                    source_text="def work(repo): return repo.read('base.txt').decode()\n",
                    entrypoint="work",
                )
        interrupted = failure.value
        assert interrupted.receipt.to_json()["outcome"] == "pending"
        assert interrupted.receipt.to_json()["operation_ref"] == interrupted.operation_ref
        assert isinstance(interrupted.__cause__, OSError)
        assert interrupted.candidate is not None
        assert workspace.tasks.get("read") is None
        admitted = original_owner._admitted(interrupted.operation_ref).request.to_json()
        assert admitted["intrinsic_policy"] == {}
        assert admitted["ceiling_intent"] == CEILING_INTENT_DERIVE
        assert CEILING_PROVENANCE_METADATA_KEY not in admitted["metadata"]
        assert interrupted.candidate.may_default == "ReadOnly"
        assert interrupted.candidate.metadata[CEILING_PROVENANCE_METADATA_KEY] == "derived"

    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        recovered_owner = reopened.tasks._prepared_owner(require_runtime=False)
        assert recovered_owner is not original_owner
        resumed = recovered_owner.resume(interrupted.operation_ref)
        assert resumed.to_json()["outcome"] == "pending"
        recovered = recovered_owner.read_candidate_version(interrupted.operation_ref)
        assert recovered.lock.canonical_bytes == interrupted.candidate.lock.canonical_bytes
        assert recovered.metadata == interrupted.candidate.metadata
        receipt = recovered_owner.publish_candidate(interrupted.operation_ref)
        assert receipt.to_json()["outcome"] == "published"
        selected = reopened.tasks.get("read")
        assert selected is not None
        assert selected.lock.canonical_bytes == interrupted.candidate.lock.canonical_bytes
        assert selected.metadata == {CEILING_PROVENANCE_METADATA_KEY: "derived"}


@pytest.mark.parametrize(
    "reserved_key",
    [CEILING_PROVENANCE_METADATA_KEY, DERIVED_FROM_CALLABLE_METADATA_KEY],
)
def test_reserved_registration_metadata_refuses_before_owner_or_state_change(tmp_path, monkeypatch, reserved_key):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    owner = workspace.tasks._registration_preparation
    assert isinstance(owner, RegistrationPreparationOwner)
    before_world = workspace.mg.world_oid()
    before_tasks = workspace.tasks.list()
    before_operations = tuple(item.operation_ref for item in owner.publication.retained_operations())

    def unexpected_owner(*_args, **_kwargs):
        pytest.fail("reserved metadata must refuse before prepared-owner acquisition")

    monkeypatch.setattr(workspace.tasks, "_prepared_owner", unexpected_owner)
    try:
        with pytest.raises(TaskRegistrationError, match="reserved"):
            workspace.tasks.register_source(
                task_id="work",
                module="work",
                source_text=SOURCE,
                entrypoint="work",
                metadata={reserved_key: "caller value"},
            )
        assert workspace.mg.world_oid() == before_world
        assert workspace.tasks.list() == before_tasks
        assert tuple(item.operation_ref for item in owner.publication.retained_operations()) == before_operations
    finally:
        workspace.close()


VALUE_CONTRACT = {
    "schema": "shepherd.task_contract.v4",
    "value_schema": "shepherd.task_value.v1",
    "parameters": [],
    "return_type": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.int"},
    "docstring": "",
    "intrinsic_policy": {"may_default": "ReadWrite"},
}
SOURCE = "def work() -> int: return 1\n"


def test_reopened_registration_reuses_discovery_authority(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    with workspace:
        first = workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        second = reopened.tasks.register_source(task_id="second", module="work", entrypoint="work", source_text=SOURCE)
        updated = reopened.tasks.update_source(
            "work", base_version=first.version, module="work", entrypoint="work", source_text=SOURCE
        )
        assert (first.version, second.version, updated.version) == ("v1", "v1", "v2")
        configuration = tmp_path / "workspace/.vcscore/prepared-registration.json"
        configuration.write_bytes(configuration.read_bytes() + b" ")
        with pytest.raises(PermissionError, match="configuration changed"):
            reopened.tasks.register_source(task_id="third", module="work", entrypoint="work", source_text=SOURCE)


def test_registration_returns_own_version_after_intervening_writer(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    original = prepared_ingress.register_captured_source

    def intervening(owner, captured, **kwargs):
        first = original(owner, captured, **kwargs)
        later = original(owner, captured, **{**kwargs, "base_version": first.version})
        assert later.version == "v2"
        return first

    monkeypatch.setattr(prepared_ingress, "register_captured_source", intervening)
    with workspace:
        first = workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        assert first.version == "v1"
        assert workspace.tasks.get("work").version == "v2"
        assert workspace.tasks.get("work@v1").lock == first.lock


def test_lost_publication_reply_keeps_operation_recovery_identity(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    original = RegistrationPreparationOwner.publish_candidate

    def lost_reply(owner, reference):
        original(owner, reference)
        raise OSError("reply lost after publication")

    monkeypatch.setattr(RegistrationPreparationOwner, "publish_candidate", lost_reply)
    with workspace:
        with pytest.raises(TaskRegistrationOutcomeError) as failure:
            workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        error = failure.value
        assert error.receipt.to_json()["outcome"] == "published"
        assert error.receipt.to_json()["operation_ref"] == error.operation_ref
        assert error.cleanup_pending is False
        assert "published" in str(error)
        assert isinstance(error.__cause__, OSError)
        assert error.candidate.version == "v1"
        assert workspace.tasks.inspect_registration(error.operation_ref).to_json()["outcome"] == "published"
        assert workspace.tasks.resume_registration(error.operation_ref).to_json()["outcome"] == "published"
        assert workspace.tasks.get("work").version == "v1"


@pytest.mark.parametrize("outcome", ["published_recovery_required", "conflict"])
def test_publication_outcome_preserves_receipt_and_later_writer(tmp_path, monkeypatch, outcome):
    from shepherd_dialect.workspace_control.registration_records import RegistrationReceipt

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    original = RegistrationPreparationOwner.publish_candidate

    competing = False

    def publish(owner, reference):
        nonlocal competing
        if outcome == "conflict" and not competing:
            competing = True
            workspace.tasks.register_source(task_id="winner", module="work", entrypoint="work", source_text=SOURCE)
        receipt = original(owner, reference)
        if outcome == "published_recovery_required":
            return RegistrationReceipt.from_json({**receipt.to_json(), "outcome": outcome, "cleanup_pending": True})
        return receipt

    monkeypatch.setattr(RegistrationPreparationOwner, "publish_candidate", publish)
    with workspace:
        with pytest.raises(TaskRegistrationOutcomeError) as failure:
            workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        error = failure.value
        assert error.receipt is not None, repr(error.__cause__)
        assert error.receipt.to_json()["outcome"] == outcome
        assert error.candidate.version == "v1"
        if outcome == "conflict":
            assert workspace.tasks.get("work") is None
            before = workspace.mg.world_oid()
            workspace.tasks.resume_registration(error.operation_ref)
            assert workspace.mg.world_oid() == before
        else:
            assert error.receipt.to_json()["cleanup_pending"]
            assert error.cleanup_pending is True
            assert "cleanup pending" in str(error)
            assert workspace.tasks.get("work").lock == error.candidate.lock


def test_value_run_without_filesystem_baseline_refuses_before_admission(tmp_path, monkeypatch):
    from shepherd_dialect.workspace_control.errors import RunStartError

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT, baseline=False)

    def forbidden(*_args, **_kwargs):
        pytest.fail("baseline refusal must precede executable admission")

    monkeypatch.setattr(prepared_execution, "admit_selected_task", forbidden)
    with workspace:
        workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        with pytest.raises(RunStartError, match="explicitly initialized workspace baseline"):
            workspace.run("work", placement="advisory")


@pytest.mark.parametrize("placement", ["advisory", "auto"])
def test_prepared_body_refuses_unavailable_executor_before_run_publication(tmp_path, monkeypatch, placement):
    from shepherd_dialect.workspace_control import workspace as workspace_module
    from shepherd_dialect.workspace_control.errors import RunStartError

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    monkeypatch.setattr(workspace_module, "native_jail_available", lambda: False)

    def forbidden(*_args, **_kwargs):
        pytest.fail("executor refusal must precede executable admission")

    monkeypatch.setattr(prepared_execution, "admit_selected_task", forbidden)
    with workspace:
        workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        before_world = workspace.mg.world_oid()
        before_runs = workspace.runs.list()
        before_outputs = workspace.mg.list_retained_outputs()
        with pytest.raises(RunStartError, match="prepared Body requires"):
            workspace.run("work", placement=placement)
        assert workspace.mg.world_oid() == before_world
        assert workspace.runs.list() == before_runs
        assert workspace.mg.list_retained_outputs() == before_outputs


@pytest.mark.parametrize("failure", ["cleanup", "body_and_cleanup", "publication_and_cleanup"])
def test_admission_cleanup_preserves_recorded_run_outcome(tmp_path, monkeypatch, failure):
    """Real sealing/ledger publication must precede fallible reader-pin release."""
    from vcs_core.runtime_api import BindingSnapshotCleanupError

    from shepherd_dialect.workspace_control import workspace as workspace_module
    from shepherd_dialect.workspace_control.errors import RunStartError

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    monkeypatch.setattr(workspace_module, "native_jail_available", lambda: True)
    admit = prepared_execution.admit_selected_task
    fail_cleanup = True

    def admission(*args, **kwargs):
        admitted = admit(*args, **kwargs, expected_platform=SYNTHETIC_PLATFORM)
        snapshot = admitted._snapshot
        close = snapshot.close

        def release():
            if fail_cleanup:

                def unavailable_store(*_args, **_kwargs):
                    raise OSError("injected pin-release failure")

                with monkeypatch.context() as fault:
                    fault.setattr(snapshot._manager, "store", unavailable_store)
                    close()
            else:
                close()

        monkeypatch.setattr(snapshot, "close", release)
        return admitted

    class Provider:
        provider_id = "prepared-cleanup-regression"

        def __init__(self, **_kwargs):
            pass

        def execute(self, *_args, **_kwargs):
            if failure == "body_and_cleanup":
                raise ValueError("body refused")
            return {"status": "ok", "provider": self.provider_id, "result": 1}

    def refuse_citation(*_args, **_kwargs):
        raise OSError("output citation unavailable")

    monkeypatch.setattr(prepared_execution, "admit_selected_task", admission)
    monkeypatch.setattr(prepared_execution, "PreparedRootTaskProvider", Provider)
    with workspace:
        workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        with monkeypatch.context() as publication_fault:
            if failure == "publication_and_cleanup":
                publication_fault.setattr(
                    workspace_module, "_nucleus_output_citations_for_sealed_execution", refuse_citation
                )
            with pytest.raises(RunStartError) as raised:
                workspace.run("work", placement="jail")
        cleanup = raised.value.__cause__
        assert isinstance(cleanup, BindingSnapshotCleanupError)
        record = workspace.runs.show(workspace.runs.list()[0].run_ref)
        assert record.run_ref in str(raised.value)
        assert record.task_executions[0].status == ("failed" if failure == "body_and_cleanup" else "completed")
        if failure == "body_and_cleanup":
            assert record.status == "failed"
            assert record.terminalization.world_disposition == "discarded"
            assert workspace.mg.list_retained_outputs() == ()
        else:
            assert record.status == "retained"
            assert record.terminalization.body_status == "completed"
            assert record.terminalization.world_disposition == "retained"
            assert record.terminalization.retained_custody is not None
            assert workspace.mg.list_retained_outputs()[0].state == "unconsumed"
            assert record.terminalization.output_publication_status == (
                "failed" if failure == "publication_and_cleanup" else "published"
            )
        fail_cleanup = False
        cleanup.snapshot.close()
        cleanup.snapshot.close()  # Retry and subsequent close are idempotent.
    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        assert reopened.runs.show(record.run_ref).terminalization == record.terminalization
        if failure != "body_and_cleanup":
            reopened.runs.publish_retained_workspace_output(record.run_ref)
            reopened.runs.outputs(run_ref=record.run_ref)[0].discard()


@pytest.mark.parametrize("runtime_state", ["changed", "missing"])
@pytest.mark.parametrize("pending_cleanup", [False, True])
def test_restarted_registration_recovery_does_not_require_provisioning_bytes(
    tmp_path, monkeypatch, runtime_state, pending_cleanup
):
    from vcs_core.runtime_api import PreparationImageCleanup

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    with workspace:
        with monkeypatch.context() as fault:
            if pending_cleanup:
                fault.setattr(
                    workspace.mg,
                    "cleanup_preparation_image",
                    lambda ref, _cap: PreparationImageCleanup("retry_required", ref),
                )
            else:
                publish = RegistrationPreparationOwner.publish_candidate

                def lost_reply(owner, ref):
                    publish(owner, ref)
                    raise OSError("lost publication reply")

                fault.setattr(RegistrationPreparationOwner, "publish_candidate", lost_reply)
            with pytest.raises(TaskRegistrationOutcomeError) as raised:
                workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
        reference = raised.value.operation_ref
        assert workspace.tasks.inspect_registration(reference).to_json()["cleanup_pending"] is pending_cleanup
    runtime = tmp_path / "workspace/.vcscore/prepared-runtime"
    if runtime_state == "changed":
        (runtime / INTERPRETER).write_bytes(b"changed provisioning bytes")
    else:
        shutil.rmtree(runtime)
    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        before = reopened.mg.world_oid()
        observed = reopened.tasks.inspect_registration(reference).to_json()
        assert observed["cleanup_pending"] is pending_cleanup
        recovered = reopened.tasks.resume_registration(reference).to_json()
        assert recovered["cleanup_pending"] is False
        assert reopened.mg.world_oid() == before
        assert reopened.tasks._registration_preparation.runtime is None
        with pytest.raises((PermissionError, ValueError), match="runtime"):
            reopened.tasks.register_source(task_id="next", module="work", entrypoint="work", source_text=SOURCE)
        assert reopened.mg.world_oid() == before
        assert reopened.tasks.inspect_registration(reference).to_json()["cleanup_pending"] is False
        owner = reopened.tasks._registration_preparation
        if runtime.exists():
            shutil.rmtree(runtime)
        shutil.copytree(tmp_path / "runtime-image", runtime)
        successor = reopened.tasks.register_source(task_id="next", module="work", entrypoint="work", source_text=SOURCE)
        assert successor.version == "v1"
        assert reopened.tasks._registration_preparation is owner
        assert owner.runtime is not None


def test_registration_inspection_does_not_provision_a_new_host(tmp_path, monkeypatch):
    from shepherd_dialect.workspace_control import registration_host
    from shepherd_dialect.workspace_control.errors import TaskRegistrationError

    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    workspace.close()
    root = tmp_path / "workspace"
    (root / ".vcscore/prepared-registration.json").unlink()
    shutil.rmtree(root / ".vcscore/prepared-runtime")

    def forbidden(*_args, **_kwargs):
        pytest.fail("inspection must not provision a runtime or install authority")

    monkeypatch.setattr(registration_host, "provision_registration_host", forbidden)
    with ShepherdWorkspace.discover(root, backend="copy") as reopened:
        before = reopened.mg.world_oid()
        for operation in (reopened.tasks.inspect_registration, reopened.tasks.resume_registration):
            with pytest.raises(TaskRegistrationError, match="existing host configuration"):
                operation("unknown")
        assert reopened.mg.world_oid() == before
        assert not (root / ".vcscore/prepared-registration.json").exists()


def test_registration_inspection_failure_preserves_original_error_and_identity(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    owner = workspace.tasks._registration_preparation
    failed = OSError("publication reply unavailable")
    observed = []

    def publish(reference):
        def no_inspection(ref, *, expected_request):
            assert expected_request.to_json()["task_id"] == "work"
            observed.append(ref)
            raise ValueError("journal unavailable")

        monkeypatch.setattr(owner, "inspect", no_inspection)
        raise failed

    monkeypatch.setattr(owner, "publish_candidate", publish)
    with workspace, pytest.raises(TaskRegistrationOutcomeError, match="unobserved") as failure:
        workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
    error = failure.value
    assert error.receipt is None
    assert error.cleanup_pending is None
    assert error.__cause__ is failed
    assert observed == [error.operation_ref]
    assert error.operation_ref in failed.__notes__[0]
    assert error.candidate.version == "v1"


def test_claude_refuses_changed_utf8_source_before_transport(tmp_path, monkeypatch):
    workspace, calls = _claude_fake_transport_workspace(tmp_path, monkeypatch)
    with workspace:
        version = _register_review_source(workspace)
        with monkeypatch.context() as patch:
            roots = _inject_source_read_fault(patch, "changed")
            with pytest.raises(RunStartError, match="differs from its admitted image"):
                _run_review_with_claude(workspace)
        assert calls == {"prompts": [], "launches": 0}
        assert len(roots) == 1
        assert not roots[0].exists()
        refused = workspace.runs.show("@latest")
        assert refused.task_version == version.version
        assert refused.status == "failed"
        assert refused.task_executions == ()
        assert refused.outputs == {}
        assert workspace.tasks.resolve("review") == version.lock


@pytest.mark.parametrize("provider", ["python", "static", "claude"])
def test_linked_workspace_execution_refuses_before_transport(tmp_path, monkeypatch, provider):
    from shepherd_dialect.workspace_control import workspace as facade

    workspace, calls = _claude_fake_transport_workspace(tmp_path, monkeypatch)
    with workspace:
        child = _register_review_source(workspace)
        root = workspace.tasks.register_source(
            task_id="linked",
            module="linked_task",
            entrypoint="work",
            source_text="def work(repo) -> str: return 'unreachable'\n",
            declared_dependencies={"child": child.task_id},
        )

        def forbidden(*args, **kwargs):
            pytest.fail("linked task reached execution")

        monkeypatch.setattr(facade, "enter_retained_admission", forbidden)
        monkeypatch.setattr(facade, "StaticWorkspaceRuntimeProvider", forbidden)
        kwargs = (
            {} if provider == "python" else {"runtime": {"provider": provider}, "args": {"output_path": "note.txt"}}
        )
        with pytest.raises(RunStartError, match="linked task dependencies"):
            workspace.run(root.task_id, repo=workspace.git_repo(), placement="jail", **kwargs)
        assert calls == {"prompts": [], "launches": 0}
        refused = workspace.runs.show("@latest")
        assert refused.status == "failed"
        assert refused.outputs == {}
        assert refused.task_executions == ()
        assert refused.resolved_task_graph.root == root.lock
        assert refused.resolved_task_graph.dependencies["child"].lock == child.lock


def test_inflight_admission_keeps_locked_images_when_active_selector_moves(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, _readonly_repository_contract())
    source = "def work(repo) -> str: return 'v1'\n"
    with workspace:
        version = _register_review_source(workspace, source)
        with _admit_review(workspace, version) as admission:
            selected_world = admission.world_oid
            moved = workspace.tasks.update_source(
                "review",
                base_version=version.version,
                module="review_task",
                entrypoint="work",
                source_text=source.replace("v1", "v2"),
            )
            assert workspace.tasks.resolve("review") == moved.lock
            assert workspace.mg.world_oid() != selected_world
            assert admission.lock == version.lock
            assert admission.source_files() == (("task/review_task.py", source),)
            with admission.materialized_split() as (runtime, root):
                assert (root / "task/review_task.py").read_text() == source
                assert (runtime.root / INTERPRETER).read_bytes() == b"fixture"
