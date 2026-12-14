"""Transient executable admission for selected prepared task identities."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast

from vcs_core.runtime_api import (
    BindingSnapshot,
    SharedRuntimeLease,
    StoredFileImage,
    VcsCore,
    host_cache_home,
    validate_preparation_environment,
)

from shepherd_dialect.workspace_control._confined_task_executor import ConfinedTaskExecutionError
from shepherd_dialect.workspace_control._prepared_json import array, fields, record
from shepherd_dialect.workspace_control._runtime_primer import prime_prepared_runtime
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.preparation_runtime import runtime_platform, validate_task_import_names
from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract
from shepherd_dialect.workspace_control.prepared_retention import (
    validate_executable_artifact,
    validate_retained_artifact_ref,
    validate_retained_ledger,
)
from shepherd_dialect.workspace_control.prepared_source_paths import task_module_path
from shepherd_dialect.workspace_control.prepared_task_records import (
    PreparedTaskArtifact,
    PreparedTaskLock,
    validate_artifact_envelope,
)
from shepherd_dialect.workspace_control.task_values import TaskValue, encode_call
from shepherd_dialect.workspace_control.task_wire import decode_task_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from vcs_core.file_images import FileImageManifest

    from shepherd_dialect.workspace_control._confined_task_executor import ConfinedBindingAuthority


@dataclass(frozen=True)
class _AdmittedImages:
    runtime: StoredFileImage
    task: StoredFileImage
    manifests: tuple[FileImageManifest, FileImageManifest]


class ExecutableTaskAdmission:
    """Live read custody for one selected prepared task.

    This value is deliberately not serializable or reconstructible from JSON.
    Closing it releases the snapshot pins that make its verified artifact bytes
    available.  The canonical ``lock`` remains an identity record only.
    """

    def __init__(
        self,
        snapshot: BindingSnapshot,
        lock: PreparedTaskLock,
        images: _AdmittedImages,
    ) -> None:
        self._snapshot = snapshot
        self._lock = lock
        self._images = images
        self._closed = False

    @property
    def world_oid(self) -> str:
        if self._closed:
            raise ValueError("executable task admission is closed")
        world = self._snapshot.world_oid
        assert world is not None
        return world

    @property
    def lock(self) -> PreparedTaskLock:
        if self._closed:
            raise ValueError("executable task admission is closed")
        return self._lock

    @property
    def contract(self) -> PreparedTaskContract:
        return PreparedTaskContract.from_json(self.lock.to_json()["contract"])

    @property
    def artifact(self) -> PreparedTaskArtifact:
        return PreparedTaskArtifact.from_json(self.lock.to_json()["artifact"])

    @property
    def runtime_image(self) -> StoredFileImage:
        if self._closed:
            raise ValueError("executable task admission is closed")
        return self._images.runtime

    @property
    def task_image(self) -> StoredFileImage:
        if self._closed:
            raise ValueError("executable task admission is closed")
        return self._images.task

    @property
    def manifests(self) -> tuple[FileImageManifest, FileImageManifest]:
        if self._closed:
            raise ValueError("executable task admission is closed")
        return self._images.manifests

    def close(self) -> None:
        if not self._closed:
            self._snapshot.close()
            self._closed = True

    @contextmanager
    def materialized_split(self) -> Iterator[tuple[SharedRuntimeLease, Path]]:
        """Keep the admitted runtime cache and private task image through a confined run."""
        if self._closed:
            raise ValueError("executable task admission is closed")
        profile = self.artifact.to_json()["platform"]["system_profile"]
        with self._snapshot.materialize_split_images(
            TASK_ARTIFACT_BINDING,
            self._images.runtime,
            self._images.task,
            prime=lambda root: prime_prepared_runtime(root, profile),
        ) as roots:
            yield roots

    def source_files(self) -> tuple[tuple[str, str], ...]:
        """Read the selected task module from the admitted, retained task image.

        Only the task image is materialized: prompt construction needs no copy of the captured runtime.
        """
        entrypoint = self.artifact.to_json()["entrypoint"]
        module = entrypoint["module"]
        relative = task_module_path(module).as_posix()
        files = {entry["path"]: entry["sha256"] for entry in self.manifests[1].entries() if entry["kind"] == "file"}
        if relative not in files:
            raise ValueError("selected task module is absent from its admitted image")
        with self._snapshot.materialize_images(TASK_ARTIFACT_BINDING, (self.task_image,)) as root:
            try:
                raw = (root / relative).read_bytes()
                source = raw.decode("utf-8")
            except (OSError, UnicodeError) as exc:
                raise ValueError("selected task module is not readable UTF-8 source") from exc
            if hashlib.sha256(raw).hexdigest() != files[relative]:
                raise ValueError("selected task module differs from its admitted image")
        return ((relative, source),)

    def __enter__(self) -> Self:
        if self._closed:
            raise ValueError("executable task admission is closed")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


@dataclass
class PreparedRootTaskProvider:
    """Execution-bound provider for one transient prepared admission."""

    admission: ExecutableTaskAdmission
    kwargs: dict[str, object]
    binding_authorities: tuple[ConfinedBindingAuthority, ...]
    launch_metadata: dict[str, object] | None = None
    provider_id: str = "workspace-control-prepared-task"

    def execute(
        self,
        task_body: object,
        stack: object,
        context: object,
        args: object,
        *,
        execution: Any = None,
        confinement: Any = None,
    ) -> dict[str, object]:
        """Launch the captured interpreter through the issued run capability."""
        del task_body, stack, context, args
        if execution is None or confinement is None:
            raise PermissionError("prepared task execution requires run confinement authority")
        if self.launch_metadata is not None:
            identity = execution.identity
            self.launch_metadata["execution_scope"] = {
                "scope_ref": identity.scope_ref,
                "scope_name": identity.scope_name,
                "scope_instance_id": identity.scope_instance_id,
                "world_id": identity.world_id,
            }
        contract = self.admission.contract
        call, handle_positions = _bound_workspace_call(contract, self.kwargs, self.binding_authorities)
        artifact = self.admission.artifact.to_json()
        # The artifact's environment is host-written and inert; apply the preparation path's
        # reserved-key rule at launch as well, so a tampered record cannot reach the loader.
        validate_preparation_environment(artifact["environment"])
        with self.admission.materialized_split() as (runtime_lease, task_root):
            runtime_root = runtime_lease.root
            refuse_writable_grants_over_shared_runtime(confinement, runtime_root)
            request = task_root / ".shepherd-execution-request.json"
            runtime_paths = {entry["path"] for entry in self.admission.manifests[0].entries()}
            task_paths = {entry["path"] for entry in self.admission.manifests[1].entries()}

            def launch_path(relative: str) -> Path:
                if relative in runtime_paths and relative not in task_paths:
                    return runtime_root / relative
                if relative in task_paths and relative not in runtime_paths:
                    return task_root / relative
                raise ValueError("prepared launch path has no unique runtime/task role")

            import_paths = [str(launch_path(path)) for path in artifact["launch"]["import_paths"]]
            handles = []
            working = Path(execution.working_path)
            for authority in self.binding_authorities:
                relative = authority.root
                handle_root = working if relative in {"", "."} else working / relative
                if not handle_root.resolve().is_relative_to(working.resolve()):
                    raise ValueError("prepared binding root escapes the execution workspace")
                # Bound directories may be empty/absent from the captured tree.
                # Materialize them before the independent jail grant probe, as
                # the original confined provider did; never widen writable roots.
                handle_root.mkdir(parents=True, exist_ok=True)
                handles.append(
                    {
                        "parameter": authority.param,
                        "slot": handle_positions[authority.param],
                        "root": str(handle_root),
                        "writable": authority.authority == "readwrite",
                        "binding": authority.binding,
                    }
                )
            request.write_text(
                json.dumps(
                    {
                        "schema": "shepherd.prepared_task_execution.v2",
                        "import_paths": import_paths,
                        "entrypoint": artifact["entrypoint"],
                        "call": json.loads(call),
                        "handles": handles,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            runner = runtime_root / "packages/shepherd_dialect/workspace_control/_prepared_task_runner.py"
            interpreter = launch_path(artifact["launch"]["interpreter"])
            code = (
                "import sys,json,runpy;sys.path[:]=json.loads(sys.argv[1]);"
                "p=sys.argv[2];r=sys.argv[3];sys.argv=[p,r];runpy.run_path(p,run_name='__main__')"
            )
            command = [
                str(interpreter),
                "-I",
                "-S",
                "-B",
                "-c",
                code,
                json.dumps(import_paths),
                str(runner),
                str(request),
            ]
            if artifact["platform"]["os"] == "linux":
                loader = runtime_root / "runtime/lib/ld-linux-aarch64.so.1"
                command = [
                    str(loader),
                    "--inhibit-cache",
                    "--library-path",
                    str(runtime_root / "runtime/lib"),
                    *command,
                ]
            environment = {"PATH": "/usr/bin:/bin", "LANG": "C", **artifact["environment"]}
            if self.launch_metadata is not None:
                self.launch_metadata["launch_confined_attempted"] = True
                self.launch_metadata["runtime_provider"] = "prepared"
            try:
                process = execution.launch_confined(command, confinement, env=environment)
            except Exception as exc:
                raise ConfinedTaskExecutionError.monitor(exc) from exc
            except (KeyboardInterrupt, SystemExit) as exc:
                cleanup = exc.__dict__.get("_vcscore_child_cleanup")
                if self.launch_metadata is not None and isinstance(cleanup, dict):
                    self.launch_metadata["child_cleanup"] = dict(cleanup)
                raise
        if process.returncode != 0:
            try:
                error = record(decode_task_json(process.stderr, max_bytes=262_144, max_depth=64))
                fields(error, {"schema", "status", "type", "message", "traceback"})
                if error["schema"] != "shepherd.prepared_task_result.v1" or error["status"] != "error":
                    raise ValueError("unsupported prepared failure envelope")
                if any(type(error[key]) is not str for key in ("type", "message", "traceback")):
                    raise ValueError("invalid prepared failure diagnostic")
            except (TypeError, ValueError) as exc:
                raise ConfinedTaskExecutionError.body(
                    refusal_type="RuntimeError", detail="prepared task failed without a valid diagnostic"
                ) from exc
            raise ConfinedTaskExecutionError.body(
                refusal_type=cast("str", error["type"]),
                detail=f"prepared task refused ({error['type']}): {error['message']}",
            )
        result = record(decode_task_json(process.stdout, max_bytes=262_144, max_depth=64))
        fields(result, {"schema", "status", "value"})
        if result["schema"] != "shepherd.prepared_task_result.v1" or result["status"] != "ok":
            raise ValueError("prepared task returned an unsupported result envelope")
        value = contract.validate_result(TaskValue.from_json(result["value"]))
        return {"status": "ok", "provider": self.provider_id, "result": value}


def refuse_writable_grants_over_shared_runtime(confinement: object, runtime_root: Path) -> None:
    """Refuse a run whose writable grants could reach the shared runtime or the host cache home.

    The writable-grant field is required: a confinement value without it, or with anything but a
    tuple of non-empty paths, refuses before launch rather than passing as "no grants".

    The run jail grants writes beneath each writable binding root. Binding roots are checked
    against each other and the run clone elsewhere; this check keeps them away from the
    per-user cache that holds every shared runtime generation, whatever the cache home is
    set to. A writable grant inside that home is never legitimate.
    """
    missing = object()
    roots = getattr(confinement, "writable_roots", missing)
    if roots is missing:
        raise PermissionError("run confinement declares no writable-grant field; refusing to launch")
    if type(roots) is not tuple or any(not isinstance(root, (str, os.PathLike)) or not str(root) for root in roots):
        raise PermissionError("run confinement writable grants must be a tuple of non-empty paths")
    protected = (runtime_root.resolve(strict=True), host_cache_home())
    for root in roots:
        real = Path(os.path.realpath(root))
        for guarded in protected:
            if real == guarded or real.is_relative_to(guarded) or guarded.is_relative_to(real):
                raise PermissionError(
                    f"writable run grant {root} reaches the shared prepared runtime or the host cache home {guarded}"
                )


def _bound_workspace_call(
    contract: PreparedTaskContract,
    kwargs: dict[str, object],
    authorities: tuple[ConfinedBindingAuthority, ...],
) -> tuple[bytes, dict[str, int | str]]:
    """Project the one canonical bound layout into values and out-of-band handle slots."""
    slots = {authority.param: object() for authority in authorities}
    if len(slots) != len(authorities):
        raise ValueError("duplicate workspace handle authority")
    bound = contract.bind_call((), kwargs, handle_slots=slots)
    parameters = {p["name"]: p for p in map(record, array(contract.to_json()["parameters"]))}
    for authority in authorities:
        grant = record(parameters[authority.param]["grant"])
        mutates = record(array(grant["clauses"])[0])["mutates"]
        if authority.authority not in {"readonly", "readwrite"} or (authority.authority == "readwrite" and not mutates):
            raise ValueError("issued handle authority exceeds the declaration")
    positional, named = list(bound.args), dict(bound.kwargs)
    positions: dict[str, int | str] = {}
    for name, slot in slots.items():
        for index, value in enumerate(positional):
            if value is slot:
                positions[name] = index
                positional[index] = None
                break
        else:
            if named.get(name) is not slot:
                raise ValueError("bound invocation lost a handle slot")
            positions[name] = name
            named[name] = None
    return encode_call(tuple(positional), named), positions


def admit_selected_task(
    core: VcsCore,
    task_id: str,
    version: str | None = None,
    *,
    expected_platform: object | None = None,
    expected_lock: PreparedTaskLock | None = None,
) -> ExecutableTaskAdmission:
    """Admit one task from a coherent selected ledger/artifact snapshot."""
    if type(core) is not VcsCore or type(task_id) is not str or not task_id:
        raise ValueError("selected task admission requires an exact core and task identity")
    if version is not None and (type(version) is not str or not version):
        raise ValueError("selected task version must be an exact string or null")
    snapshot = core.read_binding_snapshot((TASK_LEDGER_BINDING, TASK_ARTIFACT_BINDING))
    try:
        if snapshot.world_oid is None:
            raise ValueError("selected task admission requires a published world")
        selected_ledger = snapshot.read_selected(TASK_LEDGER_BINDING)
        if selected_ledger is None:
            raise ValueError("selected task admission requires a selected task ledger")
        ledger = validate_retained_ledger(selected_ledger.payload)
        versions = array(record(ledger["tasks"]).get(task_id, []))
        matches = [
            record(item)
            for item in versions
            if (
                record(record(record(item)["lock"])["node"])["version"] == version
                if version is not None
                else record(item)["status"] == "active"
            )
        ]
        if len(matches) != 1:
            raise ValueError("selected task identity/version does not resolve exactly once")
        item = matches[0]
        lock = PreparedTaskLock.from_json(item["lock"])
        if expected_lock is not None and lock.canonical_bytes != expected_lock.canonical_bytes:
            raise ValueError("selected task differs from the resolved lock")
        artifact = PreparedTaskArtifact.from_json(lock.to_json()["artifact"])
        validate_retained_artifact_ref(item["artifact_ref"], artifact)
        artifact_ref = record(item["artifact_ref"])
        stored = tuple(StoredFileImage.from_json(record(artifact_ref[key])) for key in ("runtime_image", "task_image"))
        artifact_revision = snapshot.read_revision(
            TASK_ARTIFACT_BINDING,
            stored[0].head,
            stored[0].store_id,
            stored[0].resource_id,
        )
        retained_artifact = validate_artifact_envelope(artifact_revision)
        if retained_artifact.canonical_bytes != artifact.canonical_bytes:
            raise ValueError("selected lock differs from its retained artifact revision")
        manifests = snapshot.read_images(TASK_ARTIFACT_BINDING, stored)
        validate_task_import_names(manifests[0], manifests[1])
        validate_executable_artifact(
            artifact,
            expected_platform=runtime_platform() if expected_platform is None else expected_platform,
        )
        return ExecutableTaskAdmission(
            snapshot,
            lock,
            _AdmittedImages(stored[0], stored[1], (manifests[0], manifests[1])),
        )
    except BaseException as primary:
        try:
            snapshot.close()
        except BaseException as cleanup:
            if isinstance(primary, (KeyboardInterrupt, SystemExit)):
                primary.__dict__["_shepherd_admission_cleanup_snapshot"] = snapshot
                primary.__dict__["_shepherd_admission_cleanup_secondary"] = ("admission_cleanup", cleanup)
                raise primary from cleanup
            if isinstance(cleanup, (KeyboardInterrupt, SystemExit)):
                cleanup.__dict__["_shepherd_admission_cleanup_snapshot"] = snapshot
                cleanup.__dict__["_shepherd_admission_cleanup_secondary"] = ("admission_validation", primary)
            raise
        raise


__all__ = ["ExecutableTaskAdmission", "PreparedRootTaskProvider", "admit_selected_task"]
