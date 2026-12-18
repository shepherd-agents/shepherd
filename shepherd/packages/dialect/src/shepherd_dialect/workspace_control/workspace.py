"""Product facade for the Shepherd workspace-control core loop."""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, NoReturn, Protocol, Self

from vcs_core import InvalidRepositoryStateError, terminate_as_interrupt
from vcs_core.runtime_api import VcsCore, native_jail_available

from shepherd_dialect.confinement import BindingRootGrant
from shepherd_dialect.workspace_control._confined_task_executor import (
    ConfinedBindingAuthority,
    ConfinedProcessTaskExecutorDescriptor,
    ConfinedTaskExecutionError,
)
from shepherd_dialect.workspace_control._interruption import (
    _NucleusAuthorityRunExecutionError,
    _NucleusRetainedRunExecutionError,
    _NucleusRunExecutionError,
    _RetainedRunInterruption,
    _RetainedRunProgress,
    enter_retained_admission,
)
from shepherd_dialect.workspace_control.completion import (
    RetainedCompletion,
    completion_evidence,
    output_publication_error,
    repair_seal,
    run_trace_payload,
    workspace_control_trace_ref,
)
from shepherd_dialect.workspace_control.drivers import mint_ledger_write_authority
from shepherd_dialect.workspace_control.errors import (
    RunStartError,
    TaskNotFoundError,
    TaskRegistrationError,
    WorkspaceControlError,
)
from shepherd_dialect.workspace_control.gitrepo_handles import named_subroot_git_repo
from shepherd_dialect.workspace_control.identities import (
    GENERATED_MODULE_PREFIX,
    RunRef,
    RunRefInput,
    RunSelectorInput,
    TaskRefInput,
    WorkspaceRef,
    coerce_exact_run_ref,
    coerce_optional_run_ref,
    coerce_run_ref,
    coerce_run_selector,
    coerce_task_ref,
)
from shepherd_dialect.workspace_control.input_refs import (
    build_run_args_payload,
    validate_run_artifact_input_refs,
)
from shepherd_dialect.workspace_control.may import (
    MayProfileError,
    WorkspaceAuthorityDecision,
    canonical_may_profile_name,
    resolve_workspace_authority_decision,
)
from shepherd_dialect.workspace_control.named_bindings import NamedBindings
from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract
from shepherd_dialect.workspace_control.queries import (
    TASK_LEDGER_BINDING,
    TASK_LEDGER_SCHEMA,
    get_run,
    get_task,
    list_runs,
    list_tasks,
    outputs_for_exact_run,
    outputs_for_run,
    resolve_run_selector,
    resolve_task,
    run_output_citations,
    run_output_citations_for_exact_run,
    run_vcscore_projection,
    run_vcscore_projection_for_exact_run,
    show_run,
    trace_exact_run,
    trace_run,
)
from shepherd_dialect.workspace_control.retained_output_authority import retained_output_authority_provider_for_context
from shepherd_dialect.workspace_control.retained_outputs import _validated_retained_run_output_settlement_request
from shepherd_dialect.workspace_control.run_ledger import (
    RunLedgerPublishError,
    append_resolution,
    canonical_digest,
    complete_interrupted_run,
    publish_run_record,
    publish_terminal_run_record,
    run_ledger_payload,
    seal_owner_key,
    utc_now,
)
from shepherd_dialect.workspace_control.run_outputs import RunOutput
from shepherd_dialect.workspace_control.runtime_provider import (
    RuntimeProviderTaskExecutorDescriptor,
    WorkspaceRunRuntimePlan,
    WorkspaceRuntimePlanError,
    resolve_workspace_run_runtime_plan,
)
from shepherd_dialect.workspace_control.schemas import (
    FILESYSTEM_AUTHORITY_TERMINALIZATION_KIND,
    RETAINED_OUTPUT_SELECTION_KIND,
    DeclaredTaskDependency,
    ResolvedTask,
    ResolvedTaskGraph,
    RunEnforcement,
    RunEnforcementBasis,
    RunExecutionEvidence,
    RunLaunchContext,
    RunOperationRefs,
    RunOutputCitationRef,
    RunRecord,
    RunRetainedCustody,
    RunSummary,
    RunTerminalization,
    TaskExecutionRecord,
    TaskResolutionRecord,
    TaskSummary,
    TraceRef,
    run_trace_terminal_status,
)
from shepherd_dialect.workspace_control.session import (
    Execution,
    Inspection,
    Maintenance,
    SessionOwner,
    control_core,
    execution_core,
)
from shepherd_dialect.workspace_control.task_resolution import resolve_task_graph, select_task
from shepherd_dialect.workspace_control.task_sources import (
    _default_task_id,
    _join_bindings_to_grants,
    _single_binding_handle_authority_contract,
    _workspace_gitrepo_grant_from_contract,
    _workspace_gitrepo_grants_by_param_contract,
)
from shepherd_dialect.workspace_control.workspace_authority import (
    WORKSPACE_FILESYSTEM_AUTHORITY_BINDING_ROOTS,
    resolve_per_binding_authority,
    run_authority_context_for_decision,
    run_authority_context_for_multi_binding_decision,
    workspace_filesystem_authority_grant_clamp,
)

if TYPE_CHECKING:
    from contextlib import ExitStack
    from types import TracebackType

    from shepherd_runtime.nucleus import GitRepo
    from vcs_core.runtime_api import AuthorityDecision
    from vcs_core.spi import RawFilePut
    from vcs_core.types import RetainedOutputSelectionResult, RetainedOutputSettlementResult

    from shepherd_dialect.runtime_options import RuntimeOptions
    from shepherd_dialect.workspace_control.agent_spec import AgentSpec
    from shepherd_dialect.workspace_control.changesets import Changeset
    from shepherd_dialect.workspace_control.edit_source import EditSource
    from shepherd_dialect.workspace_control.flow_context import FlowRunContext
    from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskLock, PreparedTaskVersion
    from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
    from shepherd_dialect.workspace_control.registration_host import RegistrationHost
    from shepherd_dialect.workspace_control.registration_records import RegistrationReceipt
    from shepherd_dialect.workspace_control.run_handles import WorkspaceRun
    from shepherd_dialect.workspace_control.task_contracts import CompiledTaskContract
    from shepherd_dialect.workspace_control.task_handles import WorkspaceTask
    from shepherd_dialect.workspace_control.text_edits import TextEdit

JsonObject = dict[str, object]
LaunchSurfaceValue = Literal["python", "cli", "model_tool", "sdk", "operator"]
WorkspaceRunPlacement = Literal["auto", "advisory", "jail"]


class _UnsetType:
    """Sentinel distinguishing an explicitly-passed run option from its default.

    ``run(...)`` needs this to tell ``placement="jail"`` (an explicit choice that might
    collide with a task parameter of the same name) apart from an unpassed option that
    merely defaulted — the shadow-name guard fires only on the former.
    """

    def __repr__(self) -> str:
        return "<unset>"


_UNSET: Final = _UnsetType()

# Keyword names ``run(...)`` reserves for its own options. A task value argument can never
# be passed as a bare keyword under one of these names (Python binds it to the option), so
# a task whose *value* parameter shares one of these names must route that argument through
# ``args={...}``. Handle parameters are excluded below: ``repo=`` / ``bindings=`` are how
# those grants enter the run.
_SHADOWABLE_RUN_OPTIONS: Final = ("repo", "bindings", "args", "may", "placement", "runtime")
WorkspaceBackend = Literal["clonefile", "fuse", "kernel", "copy"]
DeclaredDependencyInput = Mapping[str, object] | str | DeclaredTaskDependency

_FENCED_RUN_START_ENV = "SHEPHERD_ENABLE_FENCED_RUN_START"
_FENCED_RUN_START_MESSAGE = (
    "V1D-015: runs.start is fenced as a compatibility entry point; use workspace.run(..., repo=...) "
    f"for the launch path, or set {_FENCED_RUN_START_ENV}=1 only for historical run-start probes"
)
_logger = logging.getLogger(__name__)

# Shepherd-level remedy for the vcs-core OrphanedOperationsError wedge — names a command a
# Shepherd user can actually run, instead of the bare `archive_orphaned_operations()` the
# substrate error names. Kept here so the CLI and the run path present one sentence.
ORPHANED_OPERATIONS_REMEDY = (
    "an earlier run left orphaned operation state. Run `shepherd run repair` to archive that state, "
    "or start another run to reclaim it automatically. Run history may still show the interrupted "
    "run as running."
)


def reclaim_dead_orphaned_operations_before_run(mg: VcsCore) -> None:
    """Reclaim a dead prior run's orphaned operation refs before starting a new run.

    The wedge this dissolves: a run interrupted by Ctrl-C, a kill, or a crash leaves an
    orphaned operation ref that blocks the next run. The workspace is already activated
    here (the vcs-core session lock is held, so a genuinely live session was refused at
    open), which is exactly what makes reclaiming safe — every orphaned operation is a
    crashed/killed prior run's bookkeeping, and the reversible substrate never published
    its world state. Best-effort and loud: a reclaim that vcs-core declines (recovery
    blocked by an interrupted lifecycle, sibling-group blocker, or entangled orphaned
    scope) leaves the orphan in place for `shepherd run repair`, and never blocks the run.
    """
    list_orphans = getattr(mg, "list_orphaned_operations", None)
    archive = getattr(mg, "archive_orphaned_operations", None)
    if not callable(list_orphans) or not callable(archive):
        return
    try:
        if not list_orphans():
            return
        reclaimed = list(archive())
    except Exception:  # noqa: BLE001 — recovery must never turn a run-start into a failure
        _logger.warning(
            "reclaim of orphaned operation refs before run was declined; leaving them for `shepherd run repair`",
            exc_info=True,
        )
        return
    if reclaimed:
        _logger.warning(
            "reclaimed %d orphaned operation(s) from a dead prior session before starting: %s",
            len(reclaimed),
            ", ".join(reclaimed),
        )


@dataclass(frozen=True)
class _TaskExecutionRecordRequest:
    """Values needed to start a root execution ledger record."""

    run_ref: str
    task_lock: PreparedTaskLock
    resolution_id: str
    metadata: Mapping[str, object]


class TaskExecutorDescriptor(Protocol):
    """Ledger identity of the selected root execution mechanism."""

    @property
    def executor_kind(self) -> Literal["in_process", "process", "confined_process"]: ...

    @property
    def executor_id(self) -> str: ...

    @property
    def executor_policy(self) -> str: ...


@dataclass(frozen=True)
class RetainedExecutionPlan:
    """Selected retained-run execution monitor plan and durable evidence shape."""

    mode: Literal["in_process", "confined_process"]
    provider: str
    executor_kind: Literal["in_process", "confined_process"]
    profile: str
    authority_basis: str
    requested_monitor: str | None = None
    monitor_required: bool = False

    def to_descriptor(
        self,
        *,
        established_monitor: str | None = None,
        monitor_refusal: Mapping[str, object] | None = None,
        prelaunch_refusal: Mapping[str, object] | None = None,
        body_refusal: Mapping[str, object] | None = None,
    ) -> JsonObject:
        return {
            "mode": self.mode,
            "provider": self.provider,
            "executor_kind": self.executor_kind,
            "profile": self.profile,
            "authority_basis": self.authority_basis,
            "requested_monitor": self.requested_monitor,
            "monitor_required": self.monitor_required,
            "established_monitor": established_monitor,
            "monitor_refusal": None if monitor_refusal is None else dict(monitor_refusal),
            "prelaunch_refusal": None if prelaunch_refusal is None else dict(prelaunch_refusal),
            "body_refusal": None if body_refusal is None else dict(body_refusal),
        }


@dataclass(frozen=True)
class _WorkspaceRunPlacementDecision:
    requested: WorkspaceRunPlacement
    resolved: Literal["advisory", "jail"]
    execution_descriptor: JsonObject
    initial_enforcement_basis: RunEnforcementBasis

    def task_execution_metadata(self) -> JsonObject:
        return {
            "requested_placement": self.requested,
            "resolved_placement": self.resolved,
            "placement": self.resolved,
        }

    def evidence(self) -> RunExecutionEvidence:
        return RunExecutionEvidence(
            requested_placement=self.requested,
            resolved_placement=self.resolved,
            enforcement_basis=self.initial_enforcement_basis,
            execution_descriptor=self.execution_descriptor,
        )


class ShepherdWorkspace(SessionOwner):
    """Shepherd workspace-control facade over a vcs-core workspace."""

    def __init__(
        self,
        mg: VcsCore,
        *,
        trace_store_path: str | Path | None = None,
        workspace_path: str | Path | None = None,
        registration_host: RegistrationHost | None = None,
    ) -> None:
        super().__init__(Execution(mg))
        self._registration_host = registration_host
        self.workspace_path = None if workspace_path is None else Path(workspace_path)
        self._trace_store_path = Path(trace_store_path) if trace_store_path is not None else None
        self.tasks = TaskLibraryClient(self)
        self.runs = RunControlClient(self)
        from shepherd_dialect.workspace_control.flows import FlowControlClient

        self.flows = FlowControlClient(self)
        # LC-1: named multi-binding acquisition. The component owns `name -> realpath(root)` for
        # disjoint sub-root bindings plus the returned handles for `ws[name]`, and resolves a run's
        # `bindings=` to the recorded roots the jail/authority lowering consume (LC-2/LC-3); it is
        # empty for the single-binding `git_repo()` path. It receives this facade's location, open
        # check and a handle-acquisition callable over `mg`, never the facade itself.
        self._named_bindings = NamedBindings(
            workspace_path=self.workspace_path,
            ensure_open=self._require_execution,
            acquire_handle=partial(named_subroot_git_repo, mg),
        )

    @property
    def trace_store_path(self) -> Path:
        self._live_session("resolve trace storage")
        return self._trace_store_path or _default_trace_store_path(self.workspace_path)

    @classmethod
    def discover(
        cls,
        cwd: str | Path = ".",
        *,
        activate: bool = True,
        backend: WorkspaceBackend | None = None,
    ) -> ShepherdWorkspace:
        """Open the initialized project root at ``cwd``. Use ``activate=False`` for read-only inspection.

        ``backend`` selects the filesystem carrier. The default ``None`` resolves
        per platform (APFS clonefile on macOS, kernel/FUSE overlay on Linux, and
        the portable copy carrier as a universal floor); pass ``"clonefile"``,
        ``"fuse"``, ``"kernel"``, or ``"copy"`` to force one explicitly.
        """
        workspace = Path(cwd).resolve()
        if not activate:
            return cls._control_workspace(workspace)
        mg, host = execution_core(workspace, backend)
        mg.activate()
        try:
            trace = Path(mg.store.repo_path) / "shepherd" / "trace.sqlite"
            return cls(mg, workspace_path=workspace, registration_host=host, trace_store_path=trace)
        except BaseException:
            mg.deactivate()
            raise

    @classmethod
    def _control_workspace(cls, workspace: Path, *, maintenance: bool = False) -> ShepherdWorkspace:
        mg = control_core(workspace, maintenance=maintenance)
        opener = cls._maintenance if maintenance else cls._inspection
        return opener(mg, workspace_path=workspace)

    @classmethod
    def _inspection(cls, mg: VcsCore, *, workspace_path: Path | None = None) -> ShepherdWorkspace:
        mg.begin_inspection()
        return cls._control_view(Inspection(mg), workspace_path)

    @classmethod
    def _maintenance(
        cls, mg: VcsCore, *, workspace_path: Path | None = None, registration: bool = False
    ) -> ShepherdWorkspace:
        commands = frozenset({("trace", "append"), ("shepherd.runs", "publish")})
        mg.begin_maintenance(commands=frozenset() if registration else commands)
        return cls._control_view(Maintenance(mg), workspace_path)

    @classmethod
    def _control_view(cls, session: Inspection, workspace_path: Path | None) -> ShepherdWorkspace:
        try:
            trace = Path(session.core.store.repo_path) / "shepherd" / "trace.sqlite"
            facade = cls(session.core, workspace_path=workspace_path, trace_store_path=trace)
            facade._session = session
            return facade
        except BaseException:
            session.close()
            raise

    def __enter__(self) -> Self:
        """Return this workspace for ``with sp.open(...) as workspace`` blocks."""
        self._live_session("enter workspace context")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        """Close the facade while preserving a body exception as the primary failure."""
        if exc_type is None:
            self.close()
            return False
        try:
            self.close()
        except Exception as close_exc:  # noqa: BLE001 - cleanup failures are secondary during unwind
            note = f"Shepherd workspace close() also failed during exception cleanup: {close_exc!r}"
            if exc is not None and hasattr(exc, "add_note"):
                exc.add_note(note)
            _logger.warning(
                "Shepherd workspace close() failed during exception cleanup",
                exc_info=(type(close_exc), close_exc, close_exc.__traceback__),
            )
        return False

    @property
    def ref(self) -> WorkspaceRef:
        """Identify the verified installation independently of its checkout path."""
        identifier = self._live_session("read workspace identity").workspace_id
        if identifier is None:
            raise WorkspaceControlError("workspace identity requires a verified installation")
        return WorkspaceRef(identifier)

    def git_repo(self) -> GitRepo:
        """Return the current selected workspace binding as a GitRepo value noun."""
        from shepherd_dialect.workspace_control.gitrepo_handles import selected_workspace_git_repo

        self._live_session("acquire workspace GitRepo")
        return selected_workspace_git_repo(self.mg)

    def read_text(self, path: str, *, repo: GitRepo | None = None) -> str:
        """Read up to 1 MiB of selected UTF-8 text, preserving all line endings."""
        from shepherd_dialect.workspace_control.text_edits import read_text

        self._live_session("read a selected file")
        return read_text(self.mg, repo=self.git_repo() if repo is None else repo, path=path)

    def read_json(self, path: str, *, repo: GitRepo | None = None) -> object:
        """Read one selected UTF-8 file and parse it as JSON."""
        return json.loads(self.read_text(path, repo=repo))

    def edit(self, path: str, value: str | EditSource, *, repo: GitRepo | None = None) -> WorkspaceRun:
        """Retain complete text or a local ``sp.FROM_CHECKOUT`` edit for review.

        Edit one non-executable regular file in an existing selected directory
        with up to 1 MiB of UTF-8 without NUL bytes. No deletion or mode changes.
        Use the same ``repo`` as an earlier read to reject stale input. Selection
        is a separate decision. Run ``vcs-core push`` after close to update disk.
        """
        from shepherd_dialect.workspace_control.text_edits import edit

        self._require_execution("edit a file")
        return edit(self, repo=self.git_repo() if repo is None else repo, path=path, value=value)

    def bind(self, *, root: str | Path, name: str) -> GitRepo:
        """Bind a named, disjoint sub-root ``GitRepo`` handle (Lane C, LC-1).

        ``root`` is a plain path (relative to the workspace, or absolute) — deliberately not
        ``GitRepo(root=…)``: the ``GitRepo`` value noun has no ``root`` field and "GitRepo is always
        a value" (sp-user-model §3). ``bind`` records ``name -> realpath(root)`` for this workspace
        (the ``binding_roots`` entry the jail/authority lowering consume in LC-2/LC-3) and returns
        the binding's full-authority ``GitRepo`` value; per-parameter grants clamp it at spawn.

        Bound roots must be **disjoint** — a root that equals, contains, or is contained by an
        existing bound root is refused **at bind time** (the §4 soundness precondition: a nested root
        is sub-root semantics, i.e. Tier-3). Single-binding ``git_repo()`` is unaffected (additive).
        The decisions live in :class:`~shepherd_dialect.workspace_control.named_bindings.NamedBindings`.
        """
        return self._named_bindings.bind(root=root, name=name)

    def __getitem__(self, name: str) -> GitRepo:
        """Look up a bound ``GitRepo`` by name (Lane C, LC-1)."""
        return self._named_bindings.lookup(name)

    def run(
        self,
        task_ref: TaskRefInput,
        /,
        *,
        repo: GitRepo | None = None,
        bindings: Mapping[str, GitRepo] | None = None,
        args: Mapping[str, Any] | None = None,
        may: str | None | _UnsetType = _UNSET,
        placement: WorkspaceRunPlacement | _UnsetType = _UNSET,
        runtime: Mapping[str, object] | RuntimeOptions | None | _UnsetType = _UNSET,
        **task_args: Any,
    ) -> WorkspaceRun:
        """Run a task against a selected or named-bound GitRepo basis.

        Handle-bearing tasks require exactly one of ``repo`` / ``bindings``. Value-only tasks
        may omit both and receive no repository grant. ``repo`` is the v0.1 single
        selected-workspace binding (handle in, retained output views out).
        ``bindings={"docs": docs, "backend": backend}`` (Lane C) runs against named
        sub-root handles from :meth:`bind`, each with its own signature grant.

        A task's own arguments are passed as keywords — ``run(task, repo=h, topic="x",
        output_path="y")`` — matching the spec's ``task.run(args)`` call shape. ``args={...}``
        remains the equivalent explicit form (and the only way to pass an argument whose name
        collides with a run option — see below); passing the same key both ways is refused.

        Execution routes through the nucleus/vcs-core retained-output producer.
        ``placement="auto"`` uses the native jail on jail-capable hosts and records
        advisory execution otherwise; ``placement="jail"`` is fail-closed. Callers
        should reacquire ``workspace.git_repo()`` after selecting an output before
        starting the next run.
        """
        self._require_execution("start a run")
        resolved_args = self._resolve_run_task_args(
            task_ref,
            repo=repo,
            bindings=bindings,
            args=args,
            task_args=task_args,
            may=may,
            placement=placement,
            runtime=runtime,
        )
        resolved_may = None if isinstance(may, _UnsetType) else may
        resolved_placement: WorkspaceRunPlacement = "auto" if isinstance(placement, _UnsetType) else placement
        resolved_runtime = None if isinstance(runtime, _UnsetType) else runtime
        # An interrupted prior run must not wedge this one: reclaim a dead run's orphaned
        # operation refs first ("just run it again"). Safe — the workspace is activated, so a
        # live session was already refused; declined reclaims fall back to `shepherd run repair`.
        reclaim_dead_orphaned_operations_before_run(self.mg)
        if repo is None and bindings is None:
            lock = self.tasks.resolve(task_ref)
            if lock is None:
                task_ref_id = coerce_task_ref(task_ref)
                raise TaskNotFoundError(
                    _task_not_found_message(task_ref_id, from_callable=_task_ref_is_callable(task_ref))
                )
            if any("grant" in parameter for parameter in lock.contract.to_json()["parameters"]):
                raise WorkspaceControlError("handle-bearing tasks require exactly one of repo= or bindings=")
            return self._run_retained_workspace(
                task_ref,
                repo=None,
                args=resolved_args,
                may=resolved_may,
                placement=resolved_placement,
                runtime=resolved_runtime,
                flow_context=None,
            )
        selected_repo, binding_roots = self._resolve_run_targets(repo, bindings)
        if binding_roots is not None:
            # Lane C LC-4: the per-binding staging path is live. `_resolve_run_targets` already
            # validated the bindings fail-closed (unbound/foreign refused); route to the confined,
            # jail-enforced multi-binding run — the syscall jail enforces each binding's grant.
            return self._run_retained_multi_binding_workspace(
                task_ref,
                binding_roots=binding_roots,
                args=resolved_args,
                may=resolved_may,
                placement=resolved_placement,
                runtime=resolved_runtime,
                flow_context=None,
            )
        assert selected_repo is not None  # _resolve_run_targets guarantees exactly one target
        return self._run_retained_workspace(
            task_ref,
            repo=selected_repo,
            args=resolved_args,
            may=resolved_may,
            placement=resolved_placement,
            runtime=resolved_runtime,
            flow_context=None,
        )

    def _resolve_run_task_args(
        self,
        task_ref: TaskRefInput,
        *,
        repo: GitRepo | None,
        bindings: Mapping[str, GitRepo] | None,
        args: Mapping[str, Any] | None,
        task_args: Mapping[str, Any],
        may: str | None | _UnsetType,
        placement: WorkspaceRunPlacement | _UnsetType,
        runtime: Mapping[str, object] | RuntimeOptions | None | _UnsetType,
    ) -> dict[str, Any] | None:
        """Merge keyword task arguments with ``args=``, refusing collisions (call-shape sugar).

        Two fail-closed checks:

        * **shadow-name guard** — a task *value* parameter named like a run option
          (``repo`` / ``bindings`` / ``args`` / ``may`` / ``placement`` / ``runtime``)
          can never receive its value as a bare keyword, because Python binds that
          keyword to the option. If such an option is passed explicitly and the task
          declares a value parameter of that name that ``args=`` did not supply, the
          argument would silently vanish into the option, so the call is refused with
          the ``args={...}`` remedy. Handle parameters (``May[GitRepo, ...]``) are
          exempt: they are fed by ``repo=`` / ``bindings=``.
        * **duplicate-key guard** — a key given both in ``args=`` and as a keyword is refused
          rather than silently resolved by precedence.
        """
        if args is not None and not isinstance(args, Mapping):
            raise WorkspaceControlError("args= must be a mapping of task argument names to values")
        explicit_args = dict(args or {})
        passed_shadowable = set()
        if repo is not None:
            passed_shadowable.add("repo")
        if bindings is not None:
            passed_shadowable.add("bindings")
        if args is not None:
            passed_shadowable.add("args")
        option_values = {"may": may, "placement": placement, "runtime": runtime}
        passed_shadowable.update(
            name for name in ("may", "placement", "runtime") if not isinstance(option_values[name], _UnsetType)
        )
        if passed_shadowable:
            value_params = _task_value_param_names(self._contract_for_ref(task_ref))
            if value_params:
                shadowed = sorted((passed_shadowable & value_params) - explicit_args.keys())
                if shadowed:
                    raise WorkspaceControlError(_shadowed_run_option_message(shadowed))
        duplicate = sorted(task_args.keys() & explicit_args.keys())
        if duplicate:
            raise WorkspaceControlError(
                f"argument(s) {duplicate} given both in args= and as keyword arguments; pass each once"
            )
        merged = {**explicit_args, **task_args}
        return merged or None

    def _contract_for_ref(self, task_ref: TaskRefInput) -> CompiledTaskContract | PreparedTaskContract | None:
        """Best-effort typed contract for a task ref — for the shadow-name guard only.

        Reads the selected prepared contract only. Returns ``None`` when the ref is unregistered,
        so the guard simply does not fire and the ref proceeds to the ordinary not-found refusal;
        a genuinely malformed call still fails closed downstream at task resolution/dispatch.
        A callable ref is never compiled here: registration is the only capture boundary, and
        improving a preflight message is not a reason to resolve source for an unregistered object.
        """
        try:
            definition = self.tasks.get(task_ref)
        except Exception:  # noqa: BLE001 - best-effort guard; an unresolvable ref just skips the guard
            return None
        if definition is not None:
            return definition.contract
        return None

    def _resolve_run_targets(
        self, repo: GitRepo | None, bindings: Mapping[str, GitRepo] | None
    ) -> tuple[GitRepo | None, dict[str, str] | None]:
        """Validate run targets to ``(selected_repo, binding_roots)`` — exactly one populated (LC-2).

        Exactly one of ``repo`` / ``bindings`` must be given. For ``bindings``, the named-binding
        component checks that every name was bound on this workspace and every handle equals the one
        bound under that name, failing closed otherwise, and returns the ``name → realpath(root)``
        map that LC-3 lowers to the per-binding jail profile.
        """
        if (repo is None) == (bindings is None):
            raise WorkspaceControlError("run requires exactly one of repo= or bindings=")
        if bindings is not None:
            return None, self._named_bindings.roots_for(bindings)
        return repo, None

    def _run_with_flow_context(
        self,
        task_ref: TaskRefInput,
        *,
        repo: GitRepo,
        flow_context: FlowRunContext,
        args: Mapping[str, Any] | None = None,
        may: str | None = None,
        placement: WorkspaceRunPlacement = "auto",
        runtime: Mapping[str, object] | RuntimeOptions | None = None,
    ) -> WorkspaceRun:
        """Run a task with internal workflow metadata attached at run start."""
        return self._run_retained_workspace(
            task_ref,
            repo=repo,
            args=args,
            may=may,
            placement=placement,
            runtime=runtime,
            flow_context=flow_context,
        )

    def _run_retained_workspace(
        self,
        task_ref: TaskRefInput,
        *,
        repo: GitRepo | None,
        args: Mapping[str, Any] | None,
        may: str | None,
        placement: WorkspaceRunPlacement,
        runtime: Mapping[str, object] | RuntimeOptions | None,
        flow_context: FlowRunContext | None,
    ) -> WorkspaceRun:
        from shepherd_dialect.workspace_control.gitrepo_handles import require_selected_workspace_git_repo
        from shepherd_dialect.workspace_control.run_handles import WorkspaceRun

        if repo is not None:
            require_selected_workspace_git_repo(self.mg, repo)
        # Pass the raw ref (which may be a task callable) so a not-found refusal can name
        # the callable-registered-under-a-custom-id case; `_start_retained_workspace_run`
        # coerces once, internally.
        record = self.runs._start_retained_workspace_run(
            task_ref,
            args=args,
            may=may,
            placement=placement,
            runtime=runtime,
            launch_surface="python",
            flow_context=flow_context,
            value_only=repo is None,
            repo=repo,
        )
        return WorkspaceRun(self, record)

    def _run_retained_multi_binding_workspace(
        self,
        task_ref: TaskRefInput,
        *,
        binding_roots: Mapping[str, str],
        args: Mapping[str, Any] | None,
        may: str | None,
        placement: WorkspaceRunPlacement,
        runtime: Mapping[str, object] | RuntimeOptions | None,
        flow_context: FlowRunContext | None,
    ) -> WorkspaceRun:
        """Start a per-binding (Lane C) retained run against named, disjoint sub-root bindings.

        Mirrors :meth:`_run_retained_workspace` but threads the ``name -> realpath(root)`` map so
        the run start can stage the signature's per-parameter grants into per-binding jail
        confinement + in-body handle authorities. The published whole-delta retained output is
        identical in shape to the single-binding path (per-binding settlement is deferred).
        """
        from shepherd_dialect.workspace_control.run_handles import WorkspaceRun

        # Raw ref through to the deep coercion (see _run_retained_workspace) so the
        # callable-registered-under-a-custom-id refusal keeps its hint on this path too.
        record = self.runs._start_retained_workspace_run(
            task_ref,
            args=args,
            may=may,
            placement=placement,
            runtime=runtime,
            launch_surface="python",
            flow_context=flow_context,
            binding_roots=binding_roots,
        )
        return WorkspaceRun(self, record)

    def select(self, output: RunOutput) -> RetainedOutputSelectionResult:
        """Select a resolved retained run output into its live parent world."""
        self._require_execution("select a retained output")
        return self._settle_retained_run_output(output, method_name="select_retained_output")

    def apply(self, output: RunOutput) -> RetainedOutputSettlementResult:
        """Apply a resolved retained run output onto its (possibly advanced) parent world.

        Where ``select`` is fast-forward-only (it fails closed if the parent moved since the
        run's fork basis), ``apply`` three-way-merges the run's whole delta onto the current
        parent when the two change sets are path-disjoint (equal-or-prefix-or-alias, T1 D2)
        and fails closed on any overlap — no content synthesis at the settlement boundary.
        Whole-output only: per-binding / sub-root apply stays gated on the ``commit_prepared``
        keystone. Consume-once, like every settlement verb.
        """
        self._require_execution("apply a retained output")
        return self._settle_retained_run_output(output, method_name="apply_retained_output")

    def release(self, output: RunOutput) -> RetainedOutputSettlementResult:
        """Consume a resolved retained run output without selecting it."""
        self._require_execution("release a retained output")
        return self._settle_retained_run_output(output, method_name="release_retained_output")

    def discard(self, output: RunOutput) -> RetainedOutputSettlementResult:
        """Consume a resolved retained run output as discarded."""
        self._require_execution("discard a retained output")
        return self._settle_retained_run_output(output, method_name="discard_retained_output")

    def _refuse_readonly_multi_binding_mutation(self, output: RunOutput, *, verb: str) -> None:
        """Enforce the any-writable settlement rule for a heterogeneous run (Lane C LC-4b).

        Settling a per-binding run's whole-delta output into the parent (select or apply) is
        allowed iff at least one binding was ReadWrite — the syscall jail guarantees the retained
        delta contains only authorized writes, so adopting the whole delta cannot apply an
        unauthorized change. ``can_mutate`` is computed explicitly from the recorded per-binding
        authority (``any(a == "readwrite")``), never via the tripwired run-wide scalar.
        Single-binding runs (no per-binding evidence) are untouched.
        """
        owner = getattr(output, "owner", None)
        if getattr(owner, "kind", None) != "run" or getattr(owner, "run_id", None) is None:
            return
        record = get_run(self.mg, owner.run_id)
        if record is None or record.authority_context is None:
            return
        per_binding = record.authority_context.per_binding_authority
        if per_binding is None:
            return
        can_mutate = any(
            isinstance(entry, Mapping) and entry.get("authority") == "readwrite" for entry in per_binding.values()
        )
        if not can_mutate:
            raise WorkspaceControlError(
                f"retained-output {verb} refused (any-writable rule): every binding in this run was "
                "ReadOnly, so nothing was authorized to mutate the workspace — adopting the whole "
                "delta is not allowed. Use release/discard instead."
            )

    # Parent-mutating settlement verbs run the authority lane; the vcs-core kind→route
    # derivation (T1 D7) keys off this map, never a free constant. The future
    # settlement-action registry's dialect row (g10).
    _MUTATING_SETTLEMENT_KINDS: ClassVar[dict[str, tuple[str, str]]] = {
        "select_retained_output": ("select", "retained_output_selection"),
        "apply_retained_output": ("apply", "retained_output_application"),
    }

    def _settle_retained_run_output(self, output: RunOutput, *, method_name: str) -> Any:
        request = _validated_retained_run_output_settlement_request(self, output)
        kwargs: dict[str, Any] = {}
        mutating = self._MUTATING_SETTLEMENT_KINDS.get(method_name)
        if mutating is not None:
            verb, transaction_kind = mutating
            self._refuse_readonly_multi_binding_mutation(request.output, verb=verb)
            provider = _retained_output_settlement_authority_provider(
                self.mg,
                request.output,
                transaction_kind=transaction_kind,
            )
            kwargs["decide"] = provider
            kwargs["effective_match_digest"] = provider.effective_match_digest
            kwargs["authority_surface_plan_digest"] = provider.authority_surface_plan_digest
            kwargs["permission_plan_digest"] = provider.permission_plan_digest
            kwargs["permission_plan_descriptor"] = provider.permission_plan_descriptor
            if provider.authority_context is not None:
                kwargs["authority_context"] = dict(provider.authority_context)
        method = getattr(self.mg, method_name, None)
        if not callable(method):
            raise WorkspaceControlError(f"VcsCore.{method_name} is required for run-output settlement")
        try:
            return method(request.handle, parent=request.parent, binding=request.binding, **kwargs)
        except InvalidRepositoryStateError as exc:
            message = str(exc)
            if method_name == "select_retained_output" and message.startswith("retained-output selection"):
                raise WorkspaceControlError(message) from exc
            if method_name == "apply_retained_output" and message.startswith(
                ("retained-output application", "Cannot apply retained output")
            ):
                raise WorkspaceControlError(message) from exc
            raise


class TaskLibraryClient:
    """Task-library read and write operations."""

    def __init__(self, workspace: ShepherdWorkspace) -> None:
        self._workspace = workspace
        # The sole prepared-registration owner, acquired lazily with host authority.
        self._registration_preparation: object | None = None
        self._registration_writes = RLock()
        self._owner_lock = RLock()

    @property
    def mg(self) -> VcsCore:
        return self._workspace.mg

    def _prepared_owner(
        self, *, require_runtime: bool = True, new_declaration: bool = False
    ) -> RegistrationPreparationOwner:
        """Issue the durable publication owner once and add worker authority only as needed."""
        from shepherd_dialect.workspace_control.registration import RegistrationPreparationOwner
        from shepherd_dialect.workspace_control.registration_host import (
            provision_registration_host,
            registration_publication,
        )

        with self._owner_lock:
            workspace = self._workspace.workspace_path
            owner = self._registration_preparation
            host = self._workspace._registration_host
            if not isinstance(owner, RegistrationPreparationOwner):
                if workspace is None:
                    raise TaskRegistrationError("registration requires a workspace path")
                policy = registration_publication(workspace, existing=not require_runtime and not new_declaration)
                if host is not None:
                    policy = host.publication
                self.mg.configure_registration_preparation(policy)
                owner = RegistrationPreparationOwner(
                    self,
                    publication=policy,
                    bootstrap=None if host is None else host.bootstrap,
                    runtime=None,
                    ledger_authority=mint_ledger_write_authority(),
                )
            if require_runtime:
                if host is not None:
                    host.check_configuration()
                if owner.runtime is None:
                    if workspace is None:
                        raise TaskRegistrationError("registration requires a workspace path")
                    if host is None:
                        host, runtime = provision_registration_host(workspace)
                        host = replace(host, publication=owner.policy)
                        self._workspace._registration_host = host
                    else:
                        runtime = host.captured_runtime()
                    owner.provision(host.bootstrap, runtime)
            return owner

    def inspect_registration(self, operation_ref: str) -> RegistrationReceipt:
        """Read the exact durable outcome without acquiring a worker."""
        self._workspace._live_session("inspect registration")
        if not isinstance(self._workspace._session, Execution):
            from shepherd_dialect.workspace_control.registration_host import inspect_registration

            return inspect_registration(self.mg, operation_ref)
        return self._prepared_owner(require_runtime=False).inspect(operation_ref)

    def cancel_registration(self, operation_ref: str) -> RegistrationReceipt:
        """Cancel an owned registration before finalization and report any cleanup debt."""
        self._workspace._require_maintenance("cancel registration")
        return self._prepared_owner(require_runtime=False).cancel(operation_ref)

    def resume_registration(self, operation_ref: str) -> RegistrationReceipt:
        """Resume one interrupted registration, never replaying a consumed preparation attempt."""
        self._workspace._require_maintenance("resume registration")
        with self._registration_writes:
            owner = self._prepared_owner(require_runtime=False)
            receipt = owner.resume(operation_ref)
            if receipt.to_json()["outcome"] != "pending":
                return receipt
            if owner.publication.read_staged_binding(operation_ref, TASK_LEDGER_BINDING) is None:
                if not owner._admitted(operation_ref).request.is_agent:
                    self._prepared_owner()
                receipt = owner.prepare_candidate(operation_ref)
                if receipt.to_json()["outcome"] != "pending":
                    return receipt
            return owner.publish_candidate(operation_ref)

    def list(self, *, status: str | None = None, prefix: str | None = None) -> tuple[TaskSummary, ...]:
        return list_tasks(self.mg, status=status, prefix=prefix)

    def get(self, task_ref: TaskRefInput) -> PreparedTaskVersion | None:
        return get_task(self.mg, coerce_task_ref(task_ref))

    def describe(self, task_ref: TaskRefInput) -> JsonObject | None:
        """Return a user-facing task definition description."""
        task = self.get(task_ref)
        if task is None:
            return None
        return {
            "task": {
                "task_id": task.task_id,
                "version": task.version,
                "base_version": task.base_version,
                "status": task.status,
                "import_path": task.import_path,
                "kind": task.kind,
                "contract": task.contract.to_json(),
                "revision": task.revision.to_json(),
                **(
                    {"attestation": task.attestation.to_json()}
                    if task.kind == "python"
                    else {"validation": task.lock.to_json()["validation"]}
                ),
                "metadata": task.metadata,
            },
            "artifact": task.artifact.to_json() if task.kind == "python" else None,
            "artifact_error": None,
        }

    def task(self, task_ref: TaskRefInput) -> WorkspaceTask:
        """Return a workspace-scoped task noun for the handle-in run facade."""
        from shepherd_dialect.workspace_control.task_handles import WorkspaceTask

        return WorkspaceTask(self._workspace, coerce_task_ref(task_ref))

    def resolve(self, task_ref: TaskRefInput) -> PreparedTaskLock | None:
        return resolve_task(self.mg, coerce_task_ref(task_ref))

    def register(
        self,
        source: str | AgentSpec,
        *,
        task_id: str | None = None,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
        produced_by_run: str | None = None,
        derived_from: tuple[str, ...] = (),
        source_identity: str | None = None,
    ) -> WorkspaceTask:
        """Return the exact registered task, reusing an identical active definition."""
        self._workspace._require_execution("register a task")
        return self._register_definition(
            source,
            task_id=task_id,
            base_version=None,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=produced_by_run,
            derived_from=derived_from,
            source_identity=source_identity,
        )

    def _register_definition(
        self,
        source: str | AgentSpec,
        *,
        task_id: str | None,
        base_version: str | None,
        may_default: str | None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None,
        metadata: Mapping[str, object] | None,
        produced_by_run: str | None,
        derived_from: tuple[str, ...],
        source_identity: str | None,
    ) -> WorkspaceTask:
        from shepherd_dialect.workspace_control.agent_spec import AgentSpec
        from shepherd_dialect.workspace_control.prepared_ingress import capture_import_path

        if type(source) not in (str, AgentSpec):
            raise TaskRegistrationError(
                "callable registration is unsupported; choose @sp.agent for instructions or a canonical "
                "'module:qualname' import path or register_file for managed Python"
            )
        _refuse_producer(produced_by_run, source_identity)
        if isinstance(source, str):
            captured: object = capture_import_path(source)
            name = _default_task_id(source)
        else:
            captured = source
            name = source.name
        return self._register_captured(
            captured,
            task_id=name if task_id is None else task_id,
            base_version=base_version,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=produced_by_run,
            derived_from=derived_from,
            source_identity=source_identity,
        )

    def register_file(
        self,
        path: str | Path,
        *,
        entrypoint: str,
        task_id: str | None = None,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
        derived_from: tuple[str, ...] = (),
        produced_by_run: str | None = None,
        source_identity: str | None = None,
    ) -> WorkspaceTask:
        """Capture one explicit Python file, independent of the client's import path."""
        self._workspace._require_execution("register a task file")
        _refuse_producer(produced_by_run, source_identity)
        from shepherd_dialect.workspace_control.prepared_ingress import capture_source_file

        captured = capture_source_file(path, qualname=entrypoint)
        identity = _default_task_id(f"{captured.module}:{entrypoint}") if task_id is None else task_id
        return self._register_captured(
            captured,
            task_id=identity,
            base_version=None,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=None,
            derived_from=derived_from,
            source_identity=None,
        )

    def update_file(
        self,
        task_id: str,
        path: str | Path,
        *,
        entrypoint: str,
        base_version: str,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
        derived_from: tuple[str, ...] = (),
        produced_by_run: str | None = None,
        source_identity: str | None = None,
    ) -> WorkspaceTask:
        """Replace an exact active definition using one file, without importing it."""
        self._workspace._require_execution("update a task file")
        _refuse_producer(produced_by_run, source_identity)
        from shepherd_dialect.workspace_control.prepared_ingress import capture_source_file

        return self._register_captured(
            capture_source_file(path, qualname=entrypoint),
            task_id=task_id,
            base_version=base_version,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=None,
            derived_from=derived_from,
            source_identity=None,
        )

    def _register_writer(self, spec: AgentSpec) -> WorkspaceTask:
        from shepherd_dialect.workspace_control.agent_spec import AgentSpec, writer_spec

        self._workspace._require_execution("register the text writer")
        if type(spec) is not AgentSpec or spec.canonical_bytes != writer_spec().canonical_bytes:
            raise TaskRegistrationError("invalid built-in text writer")
        return self._register_captured(
            spec,
            task_id=spec.name,
            base_version=None,
            may_default=None,
            declared_dependencies=None,
            metadata=None,
            produced_by_run=None,
            derived_from=(),
            source_identity=None,
            writer=True,
        )

    def update_source(
        self,
        task_id: str,
        *,
        base_version: str,
        module: str,
        source_text: str,
        entrypoint: str,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
        produced_by_run: str | None = None,
        derived_from: tuple[str, ...] = (),
    ) -> WorkspaceTask:
        """Commit a generated source update derived from an existing task version."""
        self._workspace._require_execution("update task source")
        _refuse_producer(produced_by_run)
        from shepherd_dialect.workspace_control.prepared_ingress import capture_source_text

        return self._register_captured(
            capture_source_text(module=module, qualname=entrypoint, source_text=source_text),
            task_id=task_id,
            base_version=base_version,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=produced_by_run,
            derived_from=derived_from,
            source_identity=None,
        )

    def register_source(
        self,
        *,
        task_id: str,
        module: str,
        source_text: str,
        entrypoint: str,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
        produced_by_run: str | None = None,
        derived_from: tuple[str, ...] = (),
    ) -> WorkspaceTask:
        """Register generated task source directly into the task artifact store.

        The task module's top-level name must not be a Python standard-library module name or a
        package of the prepared runtime (for example ``queue``, ``json``, ``shepherd`` or
        ``pydantic``); registration refuses such a name before anything is prepared.
        """
        self._workspace._require_execution("register task source")
        _refuse_producer(produced_by_run)
        from shepherd_dialect.workspace_control.prepared_ingress import capture_source_text

        return self._register_captured(
            capture_source_text(module=module, qualname=entrypoint, source_text=source_text),
            task_id=task_id,
            base_version=None,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=produced_by_run,
            derived_from=derived_from,
            source_identity=None,
        )

    def update(
        self,
        task_id: str,
        source: str | AgentSpec,
        *,
        base_version: str,
        produced_by_run: str | None = None,
        derived_from: tuple[str, ...] = (),
        source_identity: str | None = None,
        may_default: str | None = None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> WorkspaceTask:
        """Commit an updated task definition version."""
        self._workspace._require_execution("update a task")
        return self._register_definition(
            source,
            task_id=task_id,
            base_version=base_version,
            may_default=may_default,
            declared_dependencies=declared_dependencies,
            metadata=metadata,
            produced_by_run=produced_by_run,
            derived_from=derived_from,
            source_identity=source_identity,
        )

    def _register_captured(
        self,
        captured: Any,
        *,
        task_id: str,
        base_version: str | None,
        may_default: str | None,
        declared_dependencies: Mapping[str, DeclaredDependencyInput] | None,
        metadata: Mapping[str, object] | None,
        produced_by_run: str | None,
        derived_from: tuple[str, ...],
        source_identity: str | None,
        writer: bool = False,
    ) -> WorkspaceTask:
        from shepherd_dialect.workspace_control.agent_spec import AgentSpec
        from shepherd_dialect.workspace_control.prepared_ingress import register_captured_source
        from shepherd_dialect.workspace_control.prepared_task_records import WRITER_NAME
        from shepherd_dialect.workspace_control.registration_records import (
            CEILING_PROVENANCE_METADATA_KEY,
            DERIVED_FROM_CALLABLE_METADATA_KEY,
        )

        if (task_id == WRITER_NAME) != writer:
            raise TaskRegistrationError("the workspace writer name is reserved")
        resolved_metadata = dict(metadata or {})
        for reserved in (CEILING_PROVENANCE_METADATA_KEY, DERIVED_FROM_CALLABLE_METADATA_KEY):
            if reserved in resolved_metadata:
                raise TaskRegistrationError(
                    f"metadata key {reserved!r} is reserved for registration provenance and cannot be set by callers"
                )
        policy = None
        if may_default is not None:
            try:
                policy = canonical_may_profile_name(may_default)
            except MayProfileError as exc:
                raise TaskRegistrationError(str(exc)) from exc
            if policy not in {"ReadOnly", "ReadWrite"}:
                raise TaskRegistrationError("prepared registration supports ReadOnly or ReadWrite task authority")
        dependencies = _coerce_declared_dependencies(declared_dependencies)
        with self._registration_writes:
            agent = type(captured) is AgentSpec
            active = self.get(task_id)
            if active is not None and (active.kind == "agent") != agent:
                raise TaskRegistrationError("changing task implementation kind requires a new task name")
            owner = self._prepared_owner(require_runtime=not agent, new_declaration=agent)
            version = register_captured_source(
                owner,
                captured,
                task_id=task_id,
                base_version=base_version,
                may_default=policy,
                declared_dependencies={alias: value.to_json() for alias, value in dependencies.items()},
                metadata=resolved_metadata,
                produced_by_run=produced_by_run,
                derived_from=derived_from,
                source_identity=source_identity,
            )
            return self.task(f"{version.task_id}@{version.version}")

    def activate(self, task_ref: TaskRefInput) -> PreparedTaskVersion:
        """Return an already-active prepared version; preparation admits dependencies first."""
        self._workspace._require_execution("activate a task")
        task_ref_id = coerce_task_ref(task_ref)
        task = get_task(self.mg, task_ref_id)
        if task is None:
            raise TaskRegistrationError(f"no task version matches {task_ref_id!r}")
        if task.status != "active":
            raise TaskRegistrationError("prepared task versions cannot be activated without a new preparation")
        return task


def _coerce_run_query_input(run_ref: RunSelectorInput) -> tuple[str, bool]:
    """Return ``(run_ref, exact)`` for public run read/query inputs."""
    if isinstance(run_ref, RunRef):
        return coerce_run_ref(run_ref), True
    return coerce_run_selector(run_ref), False


def _coerce_optional_run_query_input(run_ref: RunSelectorInput | None) -> tuple[str | None, bool]:
    """Return ``(run_ref, exact)`` for optional public run read/query inputs."""
    if run_ref is None:
        return None, False
    return _coerce_run_query_input(run_ref)


class RunControlClient:
    """Run-control read and start operations."""

    def __init__(self, workspace: ShepherdWorkspace) -> None:
        self._workspace = workspace

    def __getitem__(self, key: RunRefInput) -> WorkspaceRun:
        """Look up one exact attempt in this workspace without running it."""
        from shepherd_dialect.workspace_control.run_handles import exact_run

        return exact_run(self._workspace, key)

    @property
    def mg(self) -> VcsCore:
        return self._workspace.mg

    def list(
        self,
        *,
        status: str | None = None,
        task_id: str | None = None,
        max_count: int | None = None,
    ) -> tuple[RunSummary, ...]:
        return list_runs(self.mg, status=status, task_id=task_id, max_count=max_count)

    def show(self, run_ref: RunSelectorInput) -> RunRecord | None:
        run_ref_id, exact_run_ref = _coerce_run_query_input(run_ref)
        if exact_run_ref:
            return get_run(self.mg, run_ref_id)
        return show_run(self.mg, run_ref_id)

    def trace(self, run_ref: RunSelectorInput, *, events: bool = False) -> Any:
        run_ref_id, exact_run_ref = _coerce_run_query_input(run_ref)
        if exact_run_ref:
            return trace_exact_run(self.mg, run_ref_id, events=events)
        return trace_run(self.mg, run_ref_id, events=events)

    def vcscore(self, run_ref: RunSelectorInput) -> Mapping[str, object] | None:
        run_ref_id, exact_run_ref = _coerce_run_query_input(run_ref)
        if exact_run_ref:
            return run_vcscore_projection_for_exact_run(self.mg, run_ref_id)
        return run_vcscore_projection(self.mg, run_ref_id)

    def output_citations(
        self,
        *,
        run_ref: RunSelectorInput | None = None,
        binding: str | None = None,
    ) -> tuple[RunOutputCitationRef, ...]:
        run_ref_id, exact_run_ref = _coerce_optional_run_query_input(run_ref)
        if exact_run_ref:
            assert run_ref_id is not None
            return run_output_citations_for_exact_run(self.mg, run_ref=run_ref_id, binding=binding)
        return run_output_citations(self.mg, run_ref=run_ref_id, binding=binding)

    def outputs(
        self,
        *,
        run_ref: RunSelectorInput | None = None,
        parent: Any = None,
        binding: str | None = None,
        state: str | None = None,
        trace_store: Any = None,
    ) -> tuple[RunOutput, ...]:
        self._workspace._live_session("read run outputs")
        owned_store = None
        if trace_store is None:
            from shepherd2.trace_store import SQLiteTraceStore

            if not self.output_citations(run_ref=run_ref, binding=binding):
                return ()
            owned_store = SQLiteTraceStore.open_readonly(self._workspace.trace_store_path)
            trace_store = owned_store
        try:
            run_ref_id, exact_run_ref = _coerce_optional_run_query_input(run_ref)
            if exact_run_ref:
                assert run_ref_id is not None
                refs = outputs_for_exact_run(
                    self.mg,
                    run_ref=run_ref_id,
                    parent=parent,
                    binding=binding,
                    state=state,
                    trace_store=trace_store,
                )
            else:
                refs = outputs_for_run(
                    self.mg,
                    run_ref=run_ref_id,
                    parent=parent,
                    binding=binding,
                    state=state,
                    trace_store=trace_store,
                )
            return tuple(RunOutput(self._workspace, ref) for ref in refs)
        finally:
            if owned_store is not None:
                owned_store.close()

    def changeset(
        self,
        run_ref: RunSelectorInput,
        *,
        output_name: str = "workspace",
        binding: str | None = None,
        state: str | None = None,
        trace_store: Any = None,
    ) -> Changeset:
        """Return a read-only changeset view for one retained run output."""
        if not isinstance(output_name, str) or not output_name:
            raise WorkspaceControlError("run changeset output_name must be a non-empty string")
        outputs = tuple(
            output
            for output in self.outputs(
                run_ref=run_ref,
                binding=binding,
                state=state,
                trace_store=trace_store,
            )
            if output.output_name == output_name
        )
        run_ref_id, _exact_run_ref = _coerce_run_query_input(run_ref)
        if not outputs:
            raise WorkspaceControlError(f"run {run_ref_id!r} has no output named {output_name!r}")
        if len(outputs) > 1:
            raise WorkspaceControlError(f"run {run_ref_id!r} has multiple outputs named {output_name!r}")
        return outputs[0].changeset()

    def output_for_settlement(
        self,
        run_ref: RunRefInput,
        *,
        output_name: str = "workspace",
        binding: str | None = None,
        trace_store: Any = None,
    ) -> RunOutput:
        """Resolve exactly one run-owned output for a mutation/settlement boundary."""
        self._workspace._require_execution("resolve a run output for settlement")
        if not isinstance(output_name, str) or not output_name:
            raise WorkspaceControlError("run output settlement output_name must be a non-empty string")
        try:
            run_ref_id = coerce_exact_run_ref(run_ref)
        except ValueError as exc:
            raise WorkspaceControlError(f"run output settlement requires an exact run identity; {exc}") from exc
        self._require_exact_run_identity_for_output_mutation(run_ref_id, operation="run output settlement")
        outputs = tuple(
            output
            for output in self.outputs(
                run_ref=RunRef(id=run_ref_id),
                binding=binding,
                trace_store=trace_store,
            )
            if output.output_name == output_name
        )
        if not outputs:
            raise WorkspaceControlError(f"run {run_ref_id!r} has no output named {output_name!r}")
        if len(outputs) > 1:
            raise WorkspaceControlError(f"run {run_ref_id!r} has multiple outputs named {output_name!r}")
        return outputs[0]

    def repair_seal(self, run_ref: str, *, cancel: bool = False, resume: bool = False) -> JsonObject:
        """Inspect or explicitly resolve one interrupted run by its full ID."""
        self._workspace._live_session("repair a run")
        if cancel or resume:
            self._workspace._require_maintenance("repair a run")
        return repair_seal(self, run_ref, cancel=cancel, resume=resume, project=_completed_launch)

    def publish_retained_workspace_output(self, run_ref: RunRefInput) -> RunRecord:
        """Publish or repair the retained workspace output for one terminal run."""
        from shepherd_dialect.workspace_control.output_transition import publish_retained_workspace_output

        self._workspace._require_maintenance("publish a retained workspace output")
        try:
            run_ref_id = coerce_exact_run_ref(run_ref)
        except ValueError as exc:
            raise WorkspaceControlError(f"run output publication requires an exact run identity; {exc}") from exc
        self._require_exact_run_identity_for_output_mutation(run_ref_id, operation="run output publication")
        return publish_retained_workspace_output(
            self.mg,
            run_ref=run_ref_id,
            trace_store_path=self._workspace.trace_store_path,
        )

    def _require_exact_run_identity_for_output_mutation(self, run_ref: str, *, operation: str) -> None:
        if get_run(self.mg, run_ref) is not None:
            return
        try:
            record = resolve_run_selector(self.mg, run_ref)
        except ValueError as exc:
            raise WorkspaceControlError(
                f"{operation} requires an exact run identity; {run_ref!r} is ambiguous"
            ) from exc
        if record is not None:
            raise WorkspaceControlError(
                f"{operation} requires an exact run identity; {run_ref!r} resolved to {record.run_ref!r}"
            )

    def resolve_task(
        self,
        task_ref: TaskRefInput,
        *,
        reason: str = "dynamic_lookup",
        parent_run_ref: RunRefInput | None = None,
        requester_task_id: str | None = None,
        requester_task_version: str | None = None,
        declared_alias: str | None = None,
        launch_surface: LaunchSurfaceValue = "python",
        metadata: Mapping[str, object] | None = None,
    ) -> TaskResolutionRecord:
        """Resolve a symbolic task ref into an exact artifact lock."""
        task_ref_id = coerce_task_ref(task_ref)
        parent_run_ref_id = coerce_optional_run_ref(parent_run_ref, field_name="parent_run_ref")
        task_payload, task_ledger_head = _selected_task_ledger_payload_with_head(self.mg)
        task = select_task(task_payload, task_ref_id)
        if task is None:
            raise TaskNotFoundError(_task_not_found_message(task_ref_id, from_callable=_task_ref_is_callable(task_ref)))
        if task.status == "draft":
            raise RunStartError(f"task {task.task_id}@{task.version} is draft; activate it after dependencies resolve")
        resolution = _task_resolution_record(
            task_ref=task_ref_id,
            task=task,
            reason=reason,
            task_ledger_head=task_ledger_head,
            parent_run_ref=parent_run_ref_id,
            requester_task_id=requester_task_id,
            requester_task_version=requester_task_version,
            declared_alias=declared_alias,
            launch_surface=launch_surface,
            metadata=metadata,
        )
        if parent_run_ref_id is not None:
            self._publish_resolution_record(parent_run_ref_id, resolution)
        return resolution

    def start(
        self,
        task_ref: TaskRefInput,
        *,
        args: Mapping[str, Any] | None = None,
        may: str | None = None,
        parent: Any = None,
        launch_surface: LaunchSurfaceValue = "python",
        reason: str | None = None,
        placement: WorkspaceRunPlacement = "auto",
    ) -> RunRecord:
        """Compatibility start surface routed through the retained nucleus spine."""
        self._workspace._require_execution("start a run")
        if os.environ.get(_FENCED_RUN_START_ENV) != "1":
            raise RunStartError(_FENCED_RUN_START_MESSAGE)
        return self.start_retained_workspace_run(
            task_ref,
            args=args,
            may=may,
            parent=parent,
            launch_surface=launch_surface,
            reason=reason,
            placement=placement,
        )

    def _start_authority_workspace_run(
        self,
        task_ref: TaskRefInput,
        *,
        execution_provider: Any,
        args: Mapping[str, Any] | None = None,
        may: str | None = None,
        parent: Any = None,
        launch_surface: LaunchSurfaceValue = "python",
        reason: str | None = None,
    ) -> RunRecord:
        """Start a task through direct filesystem authority terminalization.

        This is a private authority-lane evidence hook with an explicit,
        controlled execution provider, not the public handle-in launch surface. Public callers should use
        ``ShepherdWorkspace.run(..., repo=...)``.
        """
        task_ref_id = coerce_task_ref(task_ref)
        task_payload, task_ledger_head = _selected_task_ledger_payload_with_head(self.mg)
        task = select_task(task_payload, task_ref_id)
        if task is None:
            raise TaskNotFoundError(_task_not_found_message(task_ref_id, from_callable=_task_ref_is_callable(task_ref)))
        if task.status == "draft":
            raise RunStartError(f"task {task.task_id}@{task.version} is draft; activate it after dependencies resolve")
        try:
            resolved_graph = resolve_task_graph(task_payload, task)
        except TaskRegistrationError as exc:
            raise RunStartError(f"task dependency resolution failed: {exc}") from exc
        resolved = task
        root_resolution = _task_resolution_record(
            task_ref=task_ref_id,
            task=task,
            reason=reason or _default_resolution_reason(launch_surface),
            task_ledger_head=task_ledger_head,
            parent_run_ref=None,
            launch_surface=launch_surface,
        )
        parent_scope = self.mg.ground if parent is None else parent
        try:
            authority_decision = resolve_workspace_authority_decision(
                task_default=resolved.may_default,
                requested=may,
                gitrepo_grant=_workspace_gitrepo_grant_from_contract(resolved.contract),
            )
        except MayProfileError as exc:
            raise RunStartError(str(exc)) from exc
        single_binding_authority = (
            None
            if _workspace_gitrepo_grant_from_contract(resolved.contract) is None
            else _single_binding_handle_authority_contract(
                contract=resolved.contract,
                authority=authority_decision.repo_authority,
            )
        )
        authority_context = run_authority_context_for_decision(authority_decision)
        may_profile = authority_context.effective_may

        self._workspace.trace_store_path.parent.mkdir(parents=True, exist_ok=True)
        run_ref = f"run-{uuid.uuid4().hex[:12]}"
        started_at = _utc_now()
        run_args = dict(args or {})
        args_payload = build_run_args_payload(
            run_ref=run_ref,
            args=run_args,
            created_at=started_at,
        )
        args_digest = str(args_payload["args_digest"])
        validate_run_artifact_input_refs(self._workspace, args_payload["payload"])
        trace_ref = workspace_control_trace_ref(run_ref)
        authority_shepherd_context = _workspace_authority_shepherd_context(
            run_ref=run_ref,
            root_resolution=root_resolution,
            may_profile=may_profile,
        )
        filesystem_authority_context = _workspace_filesystem_launch_authority_context(
            authority_decision,
            shepherd_context=authority_shepherd_context,
        )
        launch_context = RunLaunchContext(
            launch_surface=launch_surface,
            may_profile=may_profile,
            handler_env_ref=None,
            settlement_policy={
                "kind": FILESYSTEM_AUTHORITY_TERMINALIZATION_KIND,
                "binding_roots": dict(WORKSPACE_FILESYSTEM_AUTHORITY_BINDING_ROOTS),
                "authority_context": filesystem_authority_context,
            },
        )
        running = RunRecord(
            run_ref=run_ref,
            task_id=resolved.task_id,
            task_version=resolved.version,
            task_revision_digest=resolved.task_revision_digest,
            task_attestation_digest=resolved.task_attestation_digest,
            resolved_task_graph_digest=resolved_graph.digest,
            task_source_identity=resolved.source_identity,
            args_digest=args_digest,
            args_ref=str(args_payload["args_ref"]),
            may_profile=may_profile,
            authority_context=authority_context,
            provider="shepherd.workspace_control.nucleus-authority.v0",
            status="running",
            terminalization=RunTerminalization(
                body_status="running",
                world_disposition="none",
                output_publication_status="not_applicable",
            ),
            trace_ref=trace_ref,
            operation_refs=RunOperationRefs(),
            input_workspace_world_oid=self.mg.world_oid(parent_scope),
            started_at=started_at,
            parent_run_ref=launch_context.parent_run_ref,
            launch_context=launch_context,
            handler_env_ref=launch_context.handler_env_ref,
            resolved_task_graph=resolved_graph,
            task_resolutions=(root_resolution,),
        )
        running = replace(
            running,
            operation_refs=replace(
                running.operation_refs,
                run_start_revision=self._publish_record(running, args_payload=args_payload),
            ),
        )
        try:
            authority_execution, completed_resolutions, task_executions = self._execute_nucleus_authority_run(
                run_ref=run_ref,
                args=run_args,
                authority_decision=authority_decision,
                parent_scope=parent_scope,
                root_resolution=root_resolution,
                resolved_graph=resolved_graph,
                single_binding_authority=single_binding_authority,
                execution_provider=execution_provider,
            )
        except _NucleusAuthorityRunExecutionError as exc:
            recovered = self._recover_authority_runtime_failure(
                running=running,
                run_ref=run_ref,
                parent_scope=parent_scope,
                resolved=resolved,
                task_resolutions=exc.task_resolutions,
                task_executions=exc.task_executions,
            )
            if recovered is not None:
                published = self._publish_terminal_record(recovered)
                if recovered.error is not None:
                    raise RunStartError(f"run {run_ref} {recovered.error['message']}") from exc.cause
                return published
            cause = exc.cause
            failed = replace(
                running,
                status="failed",
                finished_at=_utc_now(),
                error=_exception_error_evidence(cause),
                task_resolutions=exc.task_resolutions,
                task_executions=exc.task_executions,
                terminalization=RunTerminalization(
                    body_status="failed",
                    world_disposition="discarded",
                    output_publication_status="not_applicable",
                ),
            )
            self._publish_terminal_record(failed)
            raise RunStartError(f"run {run_ref} failed: {type(cause).__name__}: {cause}") from cause
        except Exception as exc:
            failed = replace(
                running,
                status="failed",
                finished_at=_utc_now(),
                error=_exception_error_evidence(exc),
                terminalization=RunTerminalization(
                    body_status="failed",
                    world_disposition="discarded",
                    output_publication_status="not_applicable",
                ),
            )
            self._publish_terminal_record(failed)
            raise RunStartError(f"run {run_ref} failed: {type(exc).__name__}: {exc}") from exc

        authority_result = authority_execution.authority_result
        authority_allowed = authority_result.outcome == "allowed" and authority_result.settlement == "merged"
        authority_error = None if authority_allowed else _authority_terminalization_error(authority_result)
        terminal_without_trace = replace(
            running,
            status="merged" if authority_allowed else "failed",
            terminal_workspace_world_oid=authority_result.parent_world_after if authority_allowed else None,
            outputs={},
            task_resolutions=completed_resolutions,
            task_executions=task_executions,
            error=authority_error,
            finished_at=_utc_now(),
            terminalization=RunTerminalization(
                body_status="completed",
                world_disposition="merged" if authority_allowed else "discarded",
                output_publication_status="not_applicable",
            ),
        )
        trace_head = self._append_run_trace(
            run_ref=run_ref,
            trace_ref=trace_ref,
            resolved=resolved,
            status=run_trace_terminal_status(terminal_without_trace),
        )
        terminal = replace(
            terminal_without_trace,
            operation_refs=replace(
                running.operation_refs,
                runtime_operation=_runtime_operation_id_for_driver_result(authority_execution.driver_result),
                authority_operation=authority_result.authority_operation_id,
                authority_settlement_operation=authority_result.settlement_operation_id,
                trace_head=trace_head,
            ),
        )
        published = self._publish_terminal_record(terminal)
        if authority_error is not None:
            raise RunStartError(f"run {run_ref} {_authority_terminalization_message(authority_result)}")
        return published

    def _recover_authority_runtime_failure(
        self,
        *,
        running: RunRecord,
        run_ref: str,
        parent_scope: Any,
        resolved: ResolvedTask,
        task_resolutions: tuple[TaskResolutionRecord, ...],
        task_executions: tuple[TaskExecutionRecord, ...],
    ) -> RunRecord | None:
        pending = _pending_filesystem_authority_settlement_for_run(self.mg, run_ref)
        if pending is None:
            return None
        settlement_operation_id = _required_pending_authority_field(pending, "settlement_operation_id")
        self.mg.recover_authority_settlements()
        settlement_record = _authority_settlement_for_operation(
            self.mg,
            parent_scope=parent_scope,
            settlement_operation_id=settlement_operation_id,
        )
        authority_allowed = (
            settlement_record.get("outcome") == "allowed" and settlement_record.get("settlement") == "merged"
        )
        authority_error = (
            None if authority_allowed else _authority_terminalization_error_from_pending(settlement_record)
        )
        terminal_without_trace = replace(
            running,
            status="merged" if authority_allowed else "failed",
            terminal_workspace_world_oid=(
                _required_pending_authority_field(settlement_record, "parent_world_after")
                if authority_allowed
                else None
            ),
            outputs={},
            task_resolutions=task_resolutions,
            task_executions=task_executions,
            error=authority_error,
            finished_at=_utc_now(),
            terminalization=RunTerminalization(
                body_status="completed",
                world_disposition="merged" if authority_allowed else "discarded",
                output_publication_status="not_applicable",
            ),
        )
        trace_head = self._append_run_trace(
            run_ref=run_ref,
            trace_ref=running.trace_ref,
            resolved=resolved,
            status=run_trace_terminal_status(terminal_without_trace),
        )
        return replace(
            terminal_without_trace,
            operation_refs=replace(
                running.operation_refs,
                runtime_operation=_pending_runtime_operation_id(settlement_record),
                authority_operation=_required_pending_authority_field(settlement_record, "authority_operation_id"),
                authority_settlement_operation=settlement_operation_id,
                trace_head=trace_head,
            ),
        )

    def start_retained_workspace_run(
        self,
        task_ref: TaskRefInput,
        *,
        args: Mapping[str, Any] | None = None,
        may: str | None = None,
        runtime: Mapping[str, object] | RuntimeOptions | None = None,
        parent: Any = None,
        launch_surface: LaunchSurfaceValue = "python",
        reason: str | None = None,
        placement: WorkspaceRunPlacement = "auto",
    ) -> RunRecord:
        """Start a registered task through the nucleus/vcs-core retained-output path."""
        return self._start_retained_workspace_run(
            task_ref,
            args=args,
            may=may,
            runtime=runtime,
            parent=parent,
            launch_surface=launch_surface,
            reason=reason,
            placement=placement,
            flow_context=None,
        )

    @terminate_as_interrupt()
    def _start_retained_workspace_run(
        self,
        task_ref: TaskRefInput,
        *,
        args: Mapping[str, Any] | None = None,
        may: str | None = None,
        runtime: Mapping[str, object] | RuntimeOptions | None = None,
        parent: Any = None,
        launch_surface: LaunchSurfaceValue = "python",
        reason: str | None = None,
        placement: WorkspaceRunPlacement = "auto",
        flow_context: FlowRunContext | None = None,
        binding_roots: Mapping[str, str] | None = None,
        value_only: bool = False,
        repo: GitRepo | None = None,
    ) -> RunRecord:
        """Start a retained workspace run with optional internal flow metadata.

        ``binding_roots`` (Lane C) selects the per-binding path: when present it carries the run's
        ``name -> realpath(root)`` map and the run stages the signature's per-parameter grants into
        per-binding jail confinement. Absent, the single-binding path is byte-identical.
        """
        task_ref_id = coerce_task_ref(task_ref)
        task_payload, task_ledger_head = _selected_task_ledger_payload_with_head(self.mg)
        task = select_task(task_payload, task_ref_id)
        if task is None:
            raise TaskNotFoundError(_task_not_found_message(task_ref_id, from_callable=_task_ref_is_callable(task_ref)))
        from shepherd_dialect.workspace_control.agent_dispatch import bind_agent, check_dispatch

        runtime_plan = _workspace_run_runtime_plan(runtime)
        if not task.declared_dependencies:
            check_dispatch(task, runtime_plan, named=binding_roots is not None)
        if value_only:
            if any("grant" in p for p in task.contract.to_json()["parameters"]):
                raise RunStartError("value-only invocation cannot acquire task handle grants")
            if self.mg.read_selected_binding_revision_with_head("workspace") is None:
                raise RunStartError("retained value execution requires an explicitly initialized workspace baseline")
        if task.status == "draft":
            raise RunStartError(f"task {task.task_id}@{task.version} is draft; activate it after dependencies resolve")
        try:
            resolved_graph = resolve_task_graph(task_payload, task)
        except TaskRegistrationError as exc:
            raise RunStartError(f"task dependency resolution failed: {exc}") from exc
        resolved = task
        root_resolution = _task_resolution_record(
            task_ref=task_ref_id,
            task=task,
            reason=reason or _default_resolution_reason(launch_surface),
            task_ledger_head=task_ledger_head,
            parent_run_ref=None,
            launch_surface=launch_surface,
        )
        parent_scope = self.mg.ground if parent is None else parent
        multi_binding: _MultiBindingRunStaging | None = None
        if binding_roots is not None:
            try:
                multi_binding = _stage_multi_binding_run(
                    contract=resolved.contract,
                    binding_roots=binding_roots,
                    task_default=resolved.may_default,
                    requested_may=may,
                    workspace_path=self._workspace.workspace_path,
                )
            except (WorkspaceControlError, MayProfileError) as exc:
                raise RunStartError(str(exc)) from exc
            authority_decision = multi_binding.decision
            authority_context = run_authority_context_for_multi_binding_decision(
                multi_binding.decision,
                per_binding_roots={a.binding: a.root for a in multi_binding.binding_authorities},
            )
            placement_decision = _multi_binding_placement_decision(placement, multi_binding)
            single_binding_authority = None
        else:
            try:
                authority_decision = resolve_workspace_authority_decision(
                    task_default=resolved.may_default,
                    requested=may,
                    gitrepo_grant=_workspace_gitrepo_grant_from_contract(resolved.contract),
                )
            except MayProfileError as exc:
                raise RunStartError(str(exc)) from exc
            single_binding_authority = (
                None
                if _workspace_gitrepo_grant_from_contract(resolved.contract) is None
                else _single_binding_handle_authority_contract(
                    contract=resolved.contract,
                    authority=authority_decision.repo_authority,
                )
            )
            authority_context = run_authority_context_for_decision(authority_decision)
            placement_decision = _workspace_run_placement_decision(
                self._workspace,
                placement,
                authority_decision=authority_decision,
            )
        may_profile = authority_context.effective_may
        _validate_workspace_runtime_plan_for_placement(runtime_plan, placement_decision)
        if multi_binding is not None and runtime_plan.uses_execution_provider:
            raise RunStartError("multi-binding runs do not support runtime execution providers")

        edit = None
        if task.kind == "agent":
            run_args, edit = bind_agent(
                self.mg,
                task,
                runtime_plan,
                args or {},
                repo=repo,
                writable=authority_decision.repo_authority == "readwrite",
            )
        else:
            run_args = dict(args or {})
        self._workspace.trace_store_path.parent.mkdir(parents=True, exist_ok=True)
        run_ref = f"run-{uuid.uuid4().hex[:12]}"
        started_at = _utc_now()
        args_payload = build_run_args_payload(
            run_ref=run_ref,
            args=run_args,
            created_at=started_at,
        )
        args_digest = str(args_payload["args_digest"])
        validate_run_artifact_input_refs(self._workspace, args_payload["payload"])
        flow_run_payload = (
            None
            if flow_context is None
            else flow_context.to_record(
                run_ref=run_ref,
                created_at=started_at,
            )
        )
        trace_ref = workspace_control_trace_ref(run_ref)
        authority_shepherd_context = _workspace_authority_shepherd_context(
            run_ref=run_ref,
            root_resolution=root_resolution,
            may_profile=may_profile,
        )
        retained_execution = _retained_execution_plan_for_decision(
            authority_decision,
            placement_decision=placement_decision,
            runtime_plan=runtime_plan,
            profile_name=None if multi_binding is None else authority_decision.may_profile_name,
        )
        placement_decision = replace(
            placement_decision,
            execution_descriptor=_run_execution_descriptor_for_plan(retained_execution),
        )
        retained_authority_provider = retained_output_authority_provider_for_context(
            authority_context,
            shepherd_context=authority_shepherd_context,
        )
        retained_authority_context = retained_authority_provider.authority_context
        if retained_authority_context is None:
            raise RunStartError("retained workspace run authority context projection failed")
        settlement_policy: JsonObject = {
            "kind": RETAINED_OUTPUT_SELECTION_KIND,
            "authority_context": retained_authority_context,
            "execution_enforcement": retained_execution.to_descriptor(),
        }
        if (runtime_policy := runtime_plan.policy_payload()) is not None:
            settlement_policy["runtime"] = runtime_policy
        launch_context = RunLaunchContext(
            launch_surface=launch_surface,
            may_profile=may_profile,
            handler_env_ref=None,
            settlement_policy=settlement_policy,
        )
        run_execution_evidence = placement_decision.evidence()
        if edit is not None:
            from vcs_core.runtime_api import fork_checkpoint

            key = seal_owner_key(run_ref, root_resolution.resolution_id)
            proof = fork_checkpoint(self.mg, key=key)
            root_resolution = replace(root_resolution, metadata={**root_resolution.metadata, "fork_checkpoint": proof})
        running = RunRecord(
            run_ref=run_ref,
            task_id=resolved.task_id,
            task_version=resolved.version,
            task_revision_digest=resolved.task_revision_digest,
            task_attestation_digest=resolved.task_attestation_digest,
            resolved_task_graph_digest=resolved_graph.digest,
            task_source_identity=resolved.source_identity,
            args_digest=args_digest,
            args_ref=str(args_payload["args_ref"]),
            may_profile=may_profile,
            authority_context=authority_context,
            provider="shepherd.workspace_control.nucleus.v0",
            enforcement="advisory",
            execution_evidence=run_execution_evidence,
            status="running",
            terminalization=RunTerminalization(
                body_status="running",
                world_disposition="none",
                output_publication_status="not_applicable",
            ),
            trace_ref=trace_ref,
            operation_refs=RunOperationRefs(),
            input_workspace_world_oid=self.mg.world_oid(parent_scope),
            started_at=started_at,
            parent_run_ref=launch_context.parent_run_ref,
            launch_context=launch_context,
            handler_env_ref=launch_context.handler_env_ref,
            resolved_task_graph=resolved_graph,
            task_resolutions=(root_resolution,),
        )
        interruption_records = _RetainedRunInterruption(
            self.mg,
            self._publish_record,
            self._publish_terminal_record,
            _exception_error_evidence,
            _run_enforcement_for_task_executions,
            _run_execution_evidence_for_task_executions,
            _failed_task_execution_record,
        )
        publish = partial(self._publish_record, args_payload=args_payload, flow_run_payload=flow_run_payload)
        if edit is not None:
            publish = partial(publish, staged_file=edit.stage(run_ref))
        running = interruption_records.publish_running(
            running,
            publish=publish,
        )
        return interruption_records.run(
            running,
            execute=partial(
                self._execute_nucleus_retained_run,
                running=running,
                args=run_args,
                edit=edit,
                authority_decision=authority_decision,
                execution_plan=retained_execution,
                parent_scope=parent_scope,
                root_resolution=root_resolution,
                resolved_graph=resolved_graph,
                placement_decision=placement_decision,
                runtime_plan=runtime_plan,
                multi_binding=multi_binding,
                single_binding_authority=single_binding_authority,
            ),
            publish_success=partial(self._publish_successful_retained_workspace_run, running),
            publish_failure=partial(self._publish_failed_retained_workspace_run, running),
        )

    def _publish_failed_retained_workspace_run(
        self,
        running: RunRecord,
        cause: BaseException,
        *,
        task_resolutions: tuple[TaskResolutionRecord, ...] | None = None,
        task_executions: tuple[TaskExecutionRecord, ...] | None = None,
    ) -> NoReturn:
        failed = replace(
            running,
            status="failed",
            launch_context=_terminal_launch_context_with_execution_evidence(
                running.launch_context,
                cause=cause,
            ),
            finished_at=_utc_now(),
            error=_exception_error_evidence(cause),
            enforcement=_run_enforcement_for_task_executions(
                () if task_executions is None else task_executions,
                fallback=running.enforcement,
            ),
            execution_evidence=_run_execution_evidence_for_task_executions(
                running.execution_evidence,
                () if task_executions is None else task_executions,
            ),
            task_resolutions=running.task_resolutions if task_resolutions is None else task_resolutions,
            task_executions=running.task_executions if task_executions is None else task_executions,
            terminalization=RunTerminalization(
                body_status="failed",
                world_disposition="discarded",
                output_publication_status="not_applicable",
            ),
        )
        self._publish_terminal_record(failed)
        raise RunStartError(f"run {running.run_ref} failed: {type(cause).__name__}: {cause}") from cause

    def _publish_successful_retained_workspace_run(
        self,
        running: RunRecord,
        *,
        sealed_execution: Any,
        completed_resolutions: tuple[TaskResolutionRecord, ...],
        task_executions: tuple[TaskExecutionRecord, ...],
    ) -> RunRecord:
        return self._complete_retained_run(
            running,
            RetainedCompletion(
                sealed_execution.handoff,
                sealed_execution.seal_result.parent,
                _runtime_operation_id_for_sealed_execution(sealed_execution),
            ),
            completed_resolutions,
            task_executions,
        )

    def _complete_retained_run(
        self,
        running: RunRecord,
        completion: RetainedCompletion,
        completed_resolutions: tuple[TaskResolutionRecord, ...],
        task_executions: tuple[TaskExecutionRecord, ...],
        *,
        recovering: RunRecord | None = None,
        existing_trace: str | None = None,
    ) -> RunRecord:
        trace_ref = running.trace_ref
        if trace_ref is None:
            raise RunStartError("retained execution has no trace identity")
        retained_custody = RunRetainedCustody.from_seal_handoff(completion.handoff)
        interrupted_terminal = replace(
            _completed_launch(running, task_executions),
            status="retained",
            terminal_workspace_world_oid=retained_custody.output_world_oid,
            task_resolutions=completed_resolutions,
            finished_at=_utc_now(),
            terminalization=RunTerminalization(
                body_status="completed",
                world_disposition="retained",
                output_publication_status="pending",
                retained_custody=retained_custody,
            ),
        )
        output_citations: dict[str, RunOutputCitationRef] = {}
        publication_error: JsonObject | None = None
        try:
            output_citations = _nucleus_output_citations_for_sealed_execution(
                self._workspace,
                trace_ref=trace_ref,
                completion=completion,
            )
        except Exception as exc:
            if recovering is not None:
                # Preserve the retry point if publication is still unavailable.
                raise
            publication_error = output_publication_error(exc, completion=completion)
        except (KeyboardInterrupt, SystemExit) as exc:
            exc.__dict__["_shepherd_interrupted_terminal_record"] = interrupted_terminal
            exc.__dict__["_shepherd_interrupted_phase"] = "output_publication"
            raise

        terminal_without_trace = replace(
            interrupted_terminal,
            outputs=output_citations,
            terminalization=RunTerminalization(
                body_status="completed",
                world_disposition="retained",
                output_publication_status="published" if output_citations else "failed",
                retained_custody=retained_custody,
                publication_error=publication_error,
            ),
        )
        try:
            trace_head = existing_trace or self._append_run_trace(
                run_ref=running.run_ref,
                trace_ref=trace_ref,
                resolved=completed_resolutions[0].task_lock,
                status=run_trace_terminal_status(terminal_without_trace),
                executions=task_executions,
            )
        except (KeyboardInterrupt, SystemExit) as exc:
            exc.__dict__["_shepherd_interrupted_terminal_record"] = terminal_without_trace
            exc.__dict__["_shepherd_interrupted_phase"] = "trace_publication"
            raise
        terminal = replace(
            terminal_without_trace,
            operation_refs=replace(
                running.operation_refs,
                runtime_operation=completion.runtime_operation,
                trace_head=trace_head,
            ),
        )
        try:
            published = (
                self._publish_terminal_record(terminal)
                if recovering is None
                else self._publish_terminal_record(terminal, recovering=recovering)
            )
        except (KeyboardInterrupt, SystemExit) as exc:
            exc.__dict__["_shepherd_interrupted_terminal_record"] = terminal
            exc.__dict__["_shepherd_interrupted_phase"] = "terminal_publication"
            raise
        if publication_error is not None:
            raise RunStartError(
                f"run {running.run_ref} retained output publication failed: "
                f"{publication_error['type']}: {publication_error['message']}"
            )
        return published

    def _execute_nucleus_retained_run(
        self,
        *,
        running: RunRecord,
        admission_stack: ExitStack,
        args: Mapping[str, Any],
        authority_decision: WorkspaceAuthorityDecision,
        execution_plan: RetainedExecutionPlan,
        parent_scope: Any,
        root_resolution: TaskResolutionRecord,
        resolved_graph: ResolvedTaskGraph,
        progress: _RetainedRunProgress,
        placement_decision: _WorkspaceRunPlacementDecision,
        runtime_plan: WorkspaceRunRuntimePlan,
        edit: TextEdit | None = None,
        multi_binding: _MultiBindingRunStaging | None = None,
        single_binding_authority: ConfinedBindingAuthority | None = None,
    ) -> tuple[Any, tuple[TaskResolutionRecord, ...], tuple[TaskExecutionRecord, ...]]:
        """Execute a workspace-control task through vcs-core's retained runtime command."""
        from vcs_core.runtime_api import CommandExecutionOptions
        from vcs_core.types import SealedExecutionOutcome

        run_ref = running.run_ref
        task_execution_metadata = placement_decision.task_execution_metadata()
        progress.metadata = task_execution_metadata
        execution_provider = self._retained_execution_provider(
            admission_stack=admission_stack,
            authority_decision=authority_decision,
            execution_plan=execution_plan,
            root_resolution=root_resolution,
            resolved_graph=resolved_graph,
            args=args,
            placement_decision=placement_decision,
            task_execution_metadata=task_execution_metadata,
            runtime_plan=runtime_plan,
            edit=edit,
            multi_binding=multi_binding,
            single_binding_authority=single_binding_authority,
            progress=progress,
        )
        executor_descriptor = (
            RuntimeProviderTaskExecutorDescriptor(execution_plan.executor_kind)
            if runtime_plan.uses_execution_provider
            else None
        )
        recorded_value, task_resolutions, task_executions = self._execute_nucleus_confined_root_runtime_run(
            run_ref=run_ref,
            authority_decision=authority_decision,
            parent_scope=parent_scope,
            root_resolution=root_resolution,
            execution_options=CommandExecutionOptions(
                success_disposition="seal",
                seal_owner=seal_owner_key(run_ref, root_resolution.resolution_id),
                seal_checkout=edit.checkout if edit is not None else None,
            ),
            execution_provider=execution_provider,
            executor_descriptor=executor_descriptor,
            task_execution_metadata=task_execution_metadata,
            error_cls=_NucleusRetainedRunExecutionError,
            running=running,
            multi_binding=multi_binding,
            single_binding_authority=single_binding_authority,
            progress=progress,
        )
        if not isinstance(recorded_value, SealedExecutionOutcome):
            raise RunStartError("nucleus retained workspace run did not return a sealed execution outcome")
        return recorded_value, task_resolutions, task_executions

    def _retained_execution_provider(
        self,
        *,
        admission_stack: ExitStack,
        authority_decision: WorkspaceAuthorityDecision,
        execution_plan: RetainedExecutionPlan,
        root_resolution: TaskResolutionRecord,
        resolved_graph: ResolvedTaskGraph,
        args: Mapping[str, Any],
        placement_decision: _WorkspaceRunPlacementDecision,
        task_execution_metadata: dict[str, object],
        runtime_plan: WorkspaceRunRuntimePlan,
        edit: TextEdit | None = None,
        progress: _RetainedRunProgress,
        multi_binding: _MultiBindingRunStaging | None = None,
        single_binding_authority: ConfinedBindingAuthority | None = None,
    ) -> Any | None:
        """Return the execution-bound provider for retained runs that require syscall enforcement."""
        if resolved_graph.dependencies:
            raise RunStartError("workspace runs do not yet support linked task dependencies")
        if runtime_plan.uses_execution_provider:
            from shepherd_dialect.workspace_control.agent_dispatch import agent_provider

            return agent_provider(
                self._workspace,
                root_resolution.task_lock,
                runtime_plan,
                args,
                authority=authority_decision.repo_authority,
                jailed=placement_decision.resolved == "jail",
                metadata=task_execution_metadata,
                edit=edit,
            )
        task_execution_metadata["launch_confined_attempted"] = False
        from shepherd_dialect.workspace_control.prepared_execution import (
            PreparedRootTaskProvider,
        )

        authorities = (
            multi_binding.binding_authorities
            if multi_binding is not None
            else (() if single_binding_authority is None else (single_binding_authority,))
        )
        return PreparedRootTaskProvider(
            admission=enter_retained_admission(self.mg, admission_stack, root_resolution.task_lock, progress),
            kwargs=dict(args),
            binding_authorities=authorities,
            launch_metadata=task_execution_metadata,
        )

    def _execute_nucleus_authority_run(
        self,
        *,
        run_ref: str,
        args: Mapping[str, Any],
        authority_decision: WorkspaceAuthorityDecision,
        parent_scope: Any,
        root_resolution: TaskResolutionRecord,
        resolved_graph: ResolvedTaskGraph,
        single_binding_authority: ConfinedBindingAuthority,
        execution_provider: Any,
    ) -> tuple[Any, tuple[TaskResolutionRecord, ...], tuple[TaskExecutionRecord, ...]]:
        """Execute a workspace-control task through authority terminalization."""
        from vcs_core.runtime_api import AuthorityExecutionOutcome

        from shepherd_dialect.workspace_control._filesystem_authority import (
            filesystem_authority_execution_options_for_clamp,
        )

        execution_options = filesystem_authority_execution_options_for_clamp(
            grant_clamp=workspace_filesystem_authority_grant_clamp(authority_decision),
            binding_roots=WORKSPACE_FILESYSTEM_AUTHORITY_BINDING_ROOTS,
            shepherd_context={
                "run_ref": run_ref,
                "task_id": root_resolution.task_lock.task_id,
                "task_version": root_resolution.task_lock.version,
                "may_profile": authority_decision.may_profile_name,
                "launch_surface": root_resolution.launch_surface,
            },
        )
        recorded_value, task_resolutions, task_executions = self._execute_nucleus_confined_root_runtime_run(
            run_ref=run_ref,
            authority_decision=authority_decision,
            parent_scope=parent_scope,
            root_resolution=root_resolution,
            execution_options=execution_options,
            error_cls=_NucleusAuthorityRunExecutionError,
            single_binding_authority=single_binding_authority,
            execution_provider=execution_provider,
            executor_descriptor=RuntimeProviderTaskExecutorDescriptor("in_process"),
            task_execution_metadata={"authority_evidence_provider": getattr(execution_provider, "provider_id", None)},
        )
        if not isinstance(recorded_value, AuthorityExecutionOutcome):
            raise RunStartError("nucleus authority workspace run did not return an authority execution outcome")
        return recorded_value, task_resolutions, task_executions

    @terminate_as_interrupt()
    def _execute_nucleus_confined_root_runtime_run(
        self,
        *,
        run_ref: str,
        authority_decision: WorkspaceAuthorityDecision,
        parent_scope: Any,
        root_resolution: TaskResolutionRecord,
        execution_options: Any,
        execution_provider: Any,
        executor_descriptor: TaskExecutorDescriptor | None,
        task_execution_metadata: Mapping[str, object] | None,
        error_cls: type[_NucleusRunExecutionError],
        running: RunRecord | None = None,
        multi_binding: _MultiBindingRunStaging | None = None,
        single_binding_authority: ConfinedBindingAuthority | None = None,
        progress: _RetainedRunProgress | None = None,
    ) -> tuple[Any, tuple[TaskResolutionRecord, ...], tuple[TaskExecutionRecord, ...]]:
        """Execute a root workspace task via an execution-bound confined provider."""
        executor = executor_descriptor or ConfinedProcessTaskExecutorDescriptor()
        execution_metadata = (
            task_execution_metadata
            if isinstance(task_execution_metadata, dict)
            else dict(task_execution_metadata or {})
        )
        if multi_binding is not None:
            # Lane C jailed path: the confined provider carries the per-binding handle authorities;
            # confinement lowers from per-binding grants through the run driver's install() seam.
            # The grants carry each bound sub-root as a working-path-relative POSIX path — the run
            # driver joins it to the clone working path (the run executes in an overlay clone whose
            # absolute path differs from the bound workspace roots). The recorded `may` is
            # provenance only (never a run-wide scalar — the S2 collapse the tripwire forbids).
            binding_grants: Any = [
                BindingRootGrant(binding=a.binding, root=a.root, writable=a.authority == "readwrite")
                for a in multi_binding.binding_authorities
            ]
        else:
            binding_grants = [] if single_binding_authority is None else None
        request = _TaskExecutionRecordRequest(
            run_ref=run_ref,
            task_lock=root_resolution.task_lock,
            resolution_id=root_resolution.resolution_id,
            metadata=execution_metadata,
        )
        started = _started_task_execution_record(executor, request)
        if progress is not None:
            progress.executions = (started,)
            progress.metadata = execution_metadata

        def task_body(_stack: Any) -> object:
            return None

        task_body.__module__ = root_resolution.task_lock.task_id.rpartition(".")[0] or task_body.__module__
        task_body.__qualname__ = root_resolution.task_lock.task_id
        task_body.__name__ = root_resolution.task_lock.task_id.rsplit(".", 1)[-1]
        completed: TaskExecutionRecord | None = None
        if running is not None:

            def capture() -> JsonObject:
                nonlocal completed
                completed = _completed_task_execution_record(replace(started, metadata=dict(execution_metadata)))
                return completion_evidence(running, _completed_launch(running, (completed,)))

            execution_options = replace(execution_options, seal_evidence=capture)
        recorded_kwargs: dict[str, Any] = {
            "task_body": task_body,
            "may": _runtime_provenance_may(authority_decision, multi_binding),
            "provider": execution_provider,
            "execution_options": execution_options,
        }
        if binding_grants is not None:
            recorded_kwargs["binding_grants"] = binding_grants
        try:
            if progress is not None:
                progress.runtime_requested = True
            recorded = self.mg.execute_recorded(
                "runtime",
                "run",
                scope=parent_scope,
                **recorded_kwargs,
            )
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            if not isinstance(exc, Exception) and error_cls is not _NucleusRetainedRunExecutionError:
                raise
            materialization = exc.__dict__.get("_vcscore_materialization_cleanup")
            if isinstance(materialization, dict):
                execution_metadata["materialization_cleanup"] = dict(materialization)
            failed_started = replace(started, metadata=dict(execution_metadata))
            raise error_cls(
                exc,
                task_resolutions=(root_resolution,),
                task_executions=(_failed_task_execution_record(failed_started, exc),),
            ) from exc
        if completed is None:
            if running is not None:
                raise RunStartError("sealed execution returned without recording completion")
            completed = _completed_task_execution_record(replace(started, metadata=dict(execution_metadata)))
        return recorded.value, (root_resolution,), (completed,)

    def _append_run_trace(
        self,
        *,
        run_ref: str,
        trace_ref: TraceRef,
        resolved: ResolvedTask | PreparedTaskLock,
        status: str,
        executions: tuple[TaskExecutionRecord, ...] = (),
    ) -> str | None:
        payload = run_trace_payload(
            run_ref=run_ref, trace_ref=trace_ref, resolved=resolved, status=status, executions=executions
        )
        outcome = self.mg.exec("trace", "append", scope=self.mg.ground, payload=payload)
        return outcome.oids[0] if outcome.oids else None

    def _publish_record(
        self,
        record: RunRecord,
        *,
        args_payload: Mapping[str, object] | None = None,
        flow_run_payload: Mapping[str, object] | None = None,
        staged_file: RawFilePut | None = None,
    ) -> str:
        return publish_run_record(
            self.mg,
            record,
            args_payload=args_payload,
            flow_run_payload=flow_run_payload,
            **({"staged_file": staged_file} if staged_file is not None else {}),
        )

    def _publish_resolution_record(self, run_ref: str, resolution: TaskResolutionRecord) -> str:
        try:
            return append_resolution(self.mg, run_ref, resolution)
        except RunLedgerPublishError as exc:
            raise RunStartError(str(exc)) from exc

    def _publish_terminal_record(self, record: RunRecord, *, recovering: RunRecord | None = None) -> RunRecord:
        if recovering is not None:
            return complete_interrupted_run(self.mg, recovering, record)
        return publish_terminal_run_record(self.mg, record)

    def _merge_current_run_state(self, record: RunRecord) -> RunRecord:
        from shepherd_dialect.workspace_control.run_ledger import merge_current_run_state

        return merge_current_run_state(self.mg, record)


def _refuse_producer(produced_by_run: str | None, source_identity: str | None = None) -> None:
    """Refuse unverifiable assertions before looking up a run or capturing source bytes."""
    if produced_by_run is not None or source_identity is not None:
        from shepherd_dialect.workspace_control.registration_records import UNSUPPORTED_PRODUCER

        raise TaskRegistrationError(UNSUPPORTED_PRODUCER)


def _task_not_found_message(task_ref_id: str, *, from_callable: bool = False) -> str:
    # Registration accepts a canonical import path or explicit source only; no active diagnostic
    # may recommend passing a callable to register().
    register_remedy = (
        "register it first with `ws.tasks.register('module:qualname')` or "
        "`ws.tasks.register_source(...)`, then run by the returned task id"
    )
    if task_ref_id.startswith(GENERATED_MODULE_PREFIX):
        hint = f" — {register_remedy}"
    elif from_callable:
        # The lookup id was derived from a task callable, but registration used a
        # different id — the caller passed `task_id=` at register time. Name that case.
        hint = (
            f" — resolved from a task callable; {register_remedy}, or if you registered "
            "with an explicit `task_id=`, run with that id string"
        )
    else:
        hint = ""
    return f"no active task matches {task_ref_id!r}{hint}"


def _task_ref_is_callable(task_ref: object) -> bool:
    return callable(task_ref) and not isinstance(task_ref, str)


def _task_value_param_names(contract: CompiledTaskContract | PreparedTaskContract | None) -> set[str] | None:
    """Names of a task's *value* parameters (everything but handle grants), or None if unknown.

    Handle parameters carry a grant in the canonical contract and are fed
    by ``repo=`` / ``bindings=``, so they are excluded. Unannotated parameters, including one
    literally named ``repo``, are value parameters. The shadow-name guard only concerns
    parameters a caller would pass as keyword values. Returns None when the schema is missing
    or malformed, which the guard treats as "cannot check, do not fire".
    """
    if contract is None:
        return None
    if isinstance(contract, PreparedTaskContract):
        parameters = contract.to_json()["parameters"]
        assert isinstance(parameters, list)
        return {
            parameter["name"]
            for parameter in parameters
            if isinstance(parameter, dict) and "grant" not in parameter and isinstance(parameter.get("name"), str)
        }
    return {parameter.name for parameter in contract.parameters if parameter.grant is None}


def _shadowed_run_option_message(shadowed: Sequence[str]) -> str:
    first = shadowed[0]
    base = (
        f"task parameter(s) {list(shadowed)} shadow reserved run option(s) of the same name; "
        f"pass ordinary values through args={{...}} (e.g. args={{{first!r}: ...}}) so the run "
        f"option and the task argument stay distinct"
    )
    if "repo" not in shadowed:
        return base
    return (
        f"{base}. If parameter 'repo' is meant to receive the workspace handle, annotate it as "
        "GitRepo or May[GitRepo, ...]"
    )


def _runtime_may_for_workspace_authority(decision: WorkspaceAuthorityDecision) -> str:
    return "ReadOnly" if decision.repo_authority == "readonly" else "Permissive"


def _runtime_provenance_may(decision: WorkspaceAuthorityDecision, multi_binding: _MultiBindingRunStaging | None) -> str:
    """Return the ``may`` string recorded as run provenance.

    Single-binding runs keep the confinement-lowering profile (``ReadOnly``/``Permissive``). A
    multi-binding run must never collapse per-binding authority to one run-wide scalar (the S2
    tripwire), so it records the run's effective profile *name* as provenance only — the enforced
    surface is the per-binding grant set, not this string.
    """
    if multi_binding is None:
        return _runtime_may_for_workspace_authority(decision)
    return decision.may_profile_name


def _multi_binding_execution_descriptor(
    staging: _MultiBindingRunStaging, *, resolved: Literal["advisory", "jail"]
) -> JsonObject:
    """Execution descriptor for a per-binding run — never reads a run-wide authority scalar."""
    profile = staging.decision.may_profile_name
    if resolved == "jail":
        return {
            "mode": "confined_process",
            "enforcement": "syscall_jail",
            "profile": profile,
            "provider": "workspace-control-confined-task",
        }
    return {
        "mode": "in_process",
        "enforcement": "advisory",
        "profile": profile,
        "provider": "in-process",
    }


def _multi_binding_placement_decision(
    placement: WorkspaceRunPlacement, staging: _MultiBindingRunStaging
) -> _WorkspaceRunPlacementDecision:
    """Resolve authority-compatible placement; the selected executor may require a stricter tier.

    ``placement="advisory"`` is REFUSED if ANY binding is read-only: an in-process device cannot
    enforce a ReadOnly grant at the syscall, so labelling such a run advisory would be dishonest.
    ``placement="auto"`` resolves provisionally to the jail on a jail-capable host, and to advisory
    otherwise. A prepared Body then requires the jail at runtime-plan validation. Advisory is never
    authority-compatible when a binding is read-only. ``placement="jail"`` fails closed if no
    native jail is available at executor validation, like the single-binding path.
    """
    requested = _resolve_workspace_run_placement(placement)
    per_binding = staging.decision.repo_authority_by_binding()
    any_readonly = any(authority == "readonly" for authority in per_binding.values())
    if requested == "advisory":
        if any_readonly:
            raise RunStartError(
                "placement='advisory' cannot satisfy a read-only binding in a multi-binding run "
                "(a ReadOnly grant is only enforceable at the syscall jail)"
            )
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="advisory",
            execution_descriptor=_multi_binding_execution_descriptor(staging, resolved="advisory"),
            initial_enforcement_basis="explicit_advisory",
        )
    if requested == "jail":
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="jail",
            execution_descriptor=_multi_binding_execution_descriptor(staging, resolved="jail"),
            initial_enforcement_basis="required_jail",
        )
    if native_jail_available():
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="jail",
            execution_descriptor=_multi_binding_execution_descriptor(staging, resolved="jail"),
            initial_enforcement_basis="auto_jail",
        )
    if any_readonly:
        raise RunStartError(
            "placement='auto' resolved to advisory on this jail-less host, but a read-only binding "
            "requires the syscall jail — refusing fail-closed rather than running unenforced"
        )
    return _WorkspaceRunPlacementDecision(
        requested=requested,
        resolved="advisory",
        execution_descriptor=_multi_binding_execution_descriptor(staging, resolved="advisory"),
        initial_enforcement_basis="auto_advisory",
    )


def _workspace_run_placement_decision(
    workspace: ShepherdWorkspace,
    placement: WorkspaceRunPlacement,
    *,
    authority_decision: WorkspaceAuthorityDecision,
) -> _WorkspaceRunPlacementDecision:
    del workspace
    requested = _resolve_workspace_run_placement(placement)
    if requested == "advisory":
        if authority_decision.repo_authority == "readonly":
            raise RunStartError("placement='advisory' cannot satisfy effective ReadOnly GitRepo authority")
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="advisory",
            execution_descriptor=_run_execution_descriptor(authority_decision, resolved="advisory"),
            initial_enforcement_basis="explicit_advisory",
        )
    if requested == "jail":
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="jail",
            execution_descriptor=_run_execution_descriptor(authority_decision, resolved="jail"),
            initial_enforcement_basis="required_jail",
        )
    if authority_decision.repo_authority == "readonly" or native_jail_available():
        return _WorkspaceRunPlacementDecision(
            requested=requested,
            resolved="jail",
            execution_descriptor=_run_execution_descriptor(authority_decision, resolved="jail"),
            initial_enforcement_basis="auto_jail",
        )
    return _WorkspaceRunPlacementDecision(
        requested=requested,
        resolved="advisory",
        execution_descriptor=_run_execution_descriptor(authority_decision, resolved="advisory"),
        initial_enforcement_basis="auto_advisory",
    )


def _resolve_workspace_run_placement(placement: str) -> WorkspaceRunPlacement:
    if placement in {"auto", "advisory", "jail"}:
        return placement  # type: ignore[return-value]
    raise RunStartError("workspace run placement must be one of: 'auto', 'advisory', 'jail'")


def _run_execution_descriptor(
    decision: WorkspaceAuthorityDecision,
    *,
    resolved: Literal["advisory", "jail"],
) -> JsonObject:
    if resolved == "jail":
        return {
            "mode": "confined_process",
            "enforcement": "syscall_jail",
            "profile": _runtime_may_for_workspace_authority(decision),
            "provider": "workspace-control-confined-task",
        }
    return {
        "mode": "in_process",
        "enforcement": "advisory",
        "profile": _runtime_may_for_workspace_authority(decision),
        "provider": "in-process",
    }


def _run_execution_descriptor_for_plan(plan: RetainedExecutionPlan) -> JsonObject:
    return {
        "mode": plan.mode,
        "enforcement": "syscall_jail" if plan.mode == "confined_process" else "advisory",
        "profile": plan.profile,
        "provider": plan.provider,
    }


def _retained_execution_plan_for_decision(
    decision: WorkspaceAuthorityDecision,
    *,
    placement_decision: _WorkspaceRunPlacementDecision,
    runtime_plan: WorkspaceRunRuntimePlan | None = None,
    profile_name: str | None = None,
) -> RetainedExecutionPlan:
    provider = runtime_plan.provider_id if runtime_plan is not None and runtime_plan.provider_id is not None else None
    # A per-binding run passes ``profile_name`` (the effective profile *name*) so this never reads
    # the run-wide authority scalar — that would collapse a heterogeneous decision (S2 tripwire).
    if placement_decision.resolved == "jail":
        return RetainedExecutionPlan(
            mode="confined_process",
            provider=provider or "workspace-control-confined-task",
            executor_kind="confined_process",
            profile=profile_name if profile_name is not None else _runtime_may_for_workspace_authority(decision),
            authority_basis=(
                "per_binding_grants"
                if profile_name is not None
                else (
                    "effective_gitrepo_readonly" if decision.repo_authority == "readonly" else "workspace_run_placement"
                )
            ),
            requested_monitor="syscall_jail",
            monitor_required=True,
        )
    return RetainedExecutionPlan(
        mode="in_process",
        provider=provider or "in-process",
        executor_kind="in_process",
        profile=profile_name if profile_name is not None else _runtime_may_for_workspace_authority(decision),
        authority_basis=(
            "per_binding_grants"
            if profile_name is not None
            else ("runtime_provider" if provider is not None else "effective_gitrepo_readwrite")
        ),
        requested_monitor=None,
        monitor_required=False,
    )


def _workspace_run_runtime_plan(value: Mapping[str, object] | RuntimeOptions | None) -> WorkspaceRunRuntimePlan:
    try:
        return resolve_workspace_run_runtime_plan(value)
    except WorkspaceRuntimePlanError as exc:
        raise RunStartError(str(exc)) from exc


def _validate_workspace_runtime_plan_for_placement(
    runtime_plan: WorkspaceRunRuntimePlan,
    placement_decision: _WorkspaceRunPlacementDecision,
) -> None:
    if runtime_plan.minimum_executor_kind == "in_process":
        return
    owner = "prepared Body" if runtime_plan.provider_kind is None else "runtime provider 'claude'"
    if placement_decision.requested == "advisory":
        raise RunStartError(f"{owner} requires placement='auto' or placement='jail'")
    if not native_jail_available():
        raise RunStartError(f"{owner} requires native jail support")
    if placement_decision.resolved != "jail":
        raise RunStartError(f"{owner} requires native jail placement")


def _completed_launch(running: RunRecord, executions: tuple[TaskExecutionRecord, ...]) -> RunRecord:
    """Project exactly the launch evidence persisted with a successful execution."""
    return replace(
        running,
        task_executions=executions,
        launch_context=_terminal_launch_context_with_execution_evidence(running.launch_context),
        enforcement=_run_enforcement_for_task_executions(executions, fallback=running.enforcement),
        execution_evidence=_run_execution_evidence_for_task_executions(running.execution_evidence, executions),
    )


def _terminal_launch_context_with_execution_evidence(
    launch_context: RunLaunchContext,
    *,
    cause: BaseException | None = None,
) -> RunLaunchContext:
    policy = launch_context.settlement_policy
    if policy is None:
        return launch_context
    raw = policy.get("execution_enforcement")
    if not isinstance(raw, Mapping) or raw.get("mode") != "confined_process":
        return launch_context
    updated = dict(raw)
    for key in ("monitor_refusal", "prelaunch_refusal", "body_refusal"):
        updated[key] = None
    if cause is None:
        updated["established_monitor"] = raw.get("requested_monitor")
    elif (confined_failure := _confined_task_execution_failure(cause)) is not None:
        updated["established_monitor"] = raw.get("requested_monitor") if confined_failure.monitor_established else None
        updated[_confined_task_failure_evidence_key(confined_failure)] = confined_failure.evidence()
    elif _is_monitor_refusal(cause):
        updated["established_monitor"] = None
        updated["monitor_refusal"] = {"type": _monitor_refusal_type(cause), "message": str(cause)}
    else:
        updated["established_monitor"] = None
        updated["prelaunch_refusal"] = {"type": type(cause).__name__, "message": str(cause)}
    return replace(launch_context, settlement_policy={**policy, "execution_enforcement": updated})


def _confined_task_execution_failure(cause: BaseException) -> ConfinedTaskExecutionError | None:
    current: BaseException | None = cause
    while current is not None:
        if isinstance(current, ConfinedTaskExecutionError):
            return current
        current = current.__cause__ if current.__cause__ is not current else None
    return None


def _confined_task_failure_evidence_key(failure: ConfinedTaskExecutionError) -> str:
    return {
        "prelaunch_refused": "prelaunch_refusal",
        "monitor_refused": "monitor_refusal",
        "body_refused": "body_refusal",
    }[failure.phase]


def _is_monitor_refusal(cause: BaseException) -> bool:
    message = str(cause)
    return type(cause).__name__ == "JailNotEstablished" or "no jail-capable" in message


def _monitor_refusal_type(cause: BaseException) -> str:
    cause_type = type(cause).__name__
    if cause_type == "JailNotEstablished" or "no jail-capable" not in str(cause):
        return cause_type
    return "JailNotEstablished"


def _workspace_authority_shepherd_context(
    *,
    run_ref: str,
    root_resolution: TaskResolutionRecord,
    may_profile: str,
) -> JsonObject:
    return {
        "run_ref": run_ref,
        "task_id": root_resolution.task_lock.task_id,
        "task_version": root_resolution.task_lock.version,
        "may_profile": may_profile,
        "launch_surface": root_resolution.launch_surface,
    }


def _workspace_authority_shepherd_context_for_record(record: RunRecord) -> JsonObject:
    return {
        "run_ref": record.run_ref,
        "task_id": record.task_id,
        "task_version": record.task_version,
        "may_profile": record.may_profile,
        "launch_surface": record.launch_context.launch_surface,
    }


def _workspace_filesystem_launch_authority_context(
    decision: WorkspaceAuthorityDecision,
    *,
    shepherd_context: Mapping[str, object],
) -> JsonObject:
    from shepherd_dialect.workspace_control._filesystem_authority import filesystem_authority_merge_provider_for_clamp

    provider = filesystem_authority_merge_provider_for_clamp(
        grant_clamp=workspace_filesystem_authority_grant_clamp(decision),
        binding_roots=WORKSPACE_FILESYSTEM_AUTHORITY_BINDING_ROOTS,
        shepherd_context=shepherd_context,
    )
    return dict(provider.authority_context)


def _nucleus_output_citations_for_sealed_execution(
    workspace: ShepherdWorkspace,
    *,
    trace_ref: TraceRef,
    completion: RetainedCompletion,
) -> dict[str, RunOutputCitationRef]:
    from shepherd_dialect.workspace_control.output_publication import publish_run_output_descriptor
    from shepherd_dialect.workspace_control.outputs import run_output_publication_from_seal_handoff

    draft = run_output_publication_from_seal_handoff(
        completion.handoff,
        parent=completion.parent,
        trace_ref=trace_ref,
    )
    return {
        draft.output_name: publish_run_output_descriptor(workspace.trace_store_path, draft, verify_custody=workspace.mg)
    }


def _authority_terminalization_error(authority_result: Any) -> JsonObject:
    return {
        "type": _authority_terminalization_error_type(authority_result),
        "message": _authority_terminalization_message(authority_result),
        "stage": "authority_terminalization",
        "authority_operation_id": authority_result.authority_operation_id,
        "authority_settlement_operation_id": authority_result.settlement_operation_id,
        "cohort_id": authority_result.cohort_id,
        "candidate_digest": authority_result.candidate_digest,
        "outcome": authority_result.outcome,
        "settlement": authority_result.settlement,
    }


def _authority_terminalization_error_from_pending(pending: Any) -> JsonObject:
    outcome = _required_pending_authority_field(pending, "outcome")
    settlement = _required_pending_authority_field(pending, "settlement")
    return {
        "type": _authority_terminalization_error_type_for(outcome, settlement),
        "message": _authority_terminalization_message_for(
            outcome,
            settlement,
            pending.get("reason_code") if isinstance(pending, Mapping) else None,
        ),
        "stage": "authority_terminalization",
        "authority_operation_id": _required_pending_authority_field(pending, "authority_operation_id"),
        "authority_settlement_operation_id": _required_pending_authority_field(pending, "settlement_operation_id"),
        "cohort_id": _required_pending_authority_field(pending, "cohort_id"),
        "candidate_digest": _required_pending_authority_field(pending, "candidate_digest"),
        "outcome": outcome,
        "settlement": settlement,
    }


def _authority_terminalization_error_type(authority_result: Any) -> str:
    return _authority_terminalization_error_type_for(authority_result.outcome, authority_result.settlement)


def _authority_terminalization_error_type_for(outcome: str, settlement: str) -> str:
    del settlement
    if outcome == "denied":
        return "AuthorityDenied"
    if outcome == "refused":
        return "AuthorityRefused"
    return "AuthoritySettlementMismatch"


def _authority_terminalization_message(authority_result: Any) -> str:
    reason_code = None
    decisions = getattr(authority_result, "decisions", ())
    if decisions:
        reason_code = getattr(decisions[-1], "reason_code", None)
    return _authority_terminalization_message_for(authority_result.outcome, authority_result.settlement, reason_code)


def _authority_terminalization_message_for(outcome: str, settlement: str, reason_code: object) -> str:
    reason = f": {reason_code}" if isinstance(reason_code, str) and reason_code else ""
    return f"authority {outcome} ({settlement}){reason}"


def _pending_filesystem_authority_settlement_for_run(mg: VcsCore, run_ref: str) -> Any | None:
    for pending in mg.authority_settlement_pending_records():
        if pending.get("transaction_kind", "filesystem_merge") != "filesystem_merge":
            continue
        authority_context = pending.get("authority_context")
        if not isinstance(authority_context, Mapping):
            continue
        shepherd = authority_context.get("shepherd")
        if isinstance(shepherd, Mapping) and shepherd.get("run_ref") == run_ref:
            return pending
    return None


def _authority_settlement_for_operation(
    mg: VcsCore,
    *,
    parent_scope: Any,
    settlement_operation_id: str,
) -> dict[str, object]:
    try:
        history = mg.resolve_operation_history(settlement_operation_id, scope=parent_scope)
    except Exception as exc:
        raise RunStartError(
            f"could not read recovered authority settlement {settlement_operation_id!r}: {exc}"
        ) from exc
    for commit in history.commits:
        metadata = getattr(commit, "metadata", None)
        if isinstance(metadata, Mapping) and metadata.get("type") == "AuthoritySettlement":
            return {**metadata, "settlement_operation_id": settlement_operation_id}
    raise RunStartError(f"recovered authority settlement {settlement_operation_id!r} has no settlement effect")


def _required_pending_authority_field(pending: Any, field_name: str) -> str:
    if not isinstance(pending, Mapping):
        raise RunStartError("authority pending settlement record must be an object")
    value = pending.get(field_name)
    if not isinstance(value, str) or not value:
        raise RunStartError(f"authority pending settlement record missing {field_name!r}")
    return value


def _pending_runtime_operation_id(pending: Any) -> str | None:
    if not isinstance(pending, Mapping):
        return None
    authority_context = pending.get("authority_context")
    if not isinstance(authority_context, Mapping):
        return None
    value = authority_context.get("runtime_operation_id")
    if isinstance(value, str) and value:
        return value
    runtime = authority_context.get("runtime")
    if isinstance(runtime, Mapping):
        value = runtime.get("operation_id")
        if isinstance(value, str) and value:
            return value
    return None


def _runtime_operation_id_for_sealed_execution(sealed_execution: Any) -> str | None:
    return _runtime_operation_id_for_driver_result(getattr(sealed_execution, "driver_result", None))


def _runtime_operation_id_for_driver_result(driver_result: Any) -> str | None:
    transitions = getattr(driver_result, "transitions", ())
    try:
        first_transition = transitions[0]
    except (IndexError, TypeError):
        return None
    payload = getattr(first_transition, "payload", None)
    if not isinstance(payload, Mapping):
        return None
    portable_core = payload.get("portable_core")
    if not isinstance(portable_core, Mapping):
        return None
    operation_id = portable_core.get("operation_id")
    return operation_id if isinstance(operation_id, str) and operation_id else None


def _retained_output_settlement_authority_provider(
    mg: VcsCore,
    output: Any,
    *,
    transaction_kind: str = "retained_output_selection",
) -> Callable[[Any], AuthorityDecision]:
    verb = "application" if transaction_kind == "retained_output_application" else "selection"
    owner = getattr(output, "owner", None)
    if getattr(owner, "kind", None) != "run" or getattr(owner, "run_id", None) is None:
        raise WorkspaceControlError(f"run-output {verb} authority requires a run-owned output")
    record = get_run(mg, owner.run_id)
    if record is None:
        raise WorkspaceControlError(f"run-output {verb} authority cannot resolve run {owner.run_id!r}")
    if record.authority_context is None:
        raise WorkspaceControlError(f"run-output {verb} authority requires a recorded run authority context")
    try:
        return retained_output_authority_provider_for_context(
            record.authority_context,
            shepherd_context=_workspace_authority_shepherd_context_for_record(record),
            transaction_kind=transaction_kind,
        )
    except (TypeError, ValueError, MayProfileError) as exc:
        raise WorkspaceControlError(str(exc)) from exc


@dataclass(frozen=True)
class _MultiBindingRunStaging:
    """Everything a fenced multi-binding run needs, staged from the signature + bindings (Lane C, LC-3f).

    ``decision`` is the S1/S2 per-binding authority decision — read only via
    :meth:`~shepherd_dialect.workspace_control.may.WorkspaceAuthorityDecision.repo_authority_by_binding`,
    never the run-wide scalar (which would trip the S2 tripwire on a ``docs:RO / backend:RW`` run).
    ``binding_grants`` carries the *absolute* bound roots the jail install
    (``install(Sequence[BindingRootGrant])``) lowers to ``writable_roots``. ``binding_authorities``
    carries the *working-path-relative* sub-roots the confined runner / in-process carrier root each
    per-binding handle at, injected by parameter name (param = binding name, per LC-3b's join).
    """

    decision: WorkspaceAuthorityDecision
    binding_grants: tuple[BindingRootGrant, ...]
    binding_authorities: tuple[ConfinedBindingAuthority, ...]


def _relativize_bound_root(bound_root: str, *, workspace_path: str | Path) -> str:
    """Relativize a bound root against the run working path, fail-closed (Lane C, LC-3f).

    Returns the working-path-relative POSIX sub-root the confined runner / in-process carrier root
    each per-binding handle at. Refuses anything that is not strictly inside the working path — an
    absolute result, a ``..`` escape, or ``.`` (the whole working path is not a sub-root) — so a
    mis-mapped root never grants a binding authority over the wrong subtree.
    """
    reference = os.path.realpath(str(workspace_path))
    try:
        rel = os.path.relpath(bound_root, reference)
    except ValueError as exc:  # e.g. different drives on Windows — refuse, never guess
        raise WorkspaceControlError(
            f"bound root {bound_root!r} is not inside the run working path {reference!r}"
        ) from exc
    if Path(rel).is_absolute() or rel == os.curdir or os.pardir in Path(rel).parts:
        raise WorkspaceControlError(
            f"bound root {bound_root!r} does not relativize to a sub-root strictly inside the run "
            f"working path {reference!r} (got {rel!r}); refusing to stage it fail-closed"
        )
    return Path(rel).as_posix()


def _stage_multi_binding_run(
    *,
    contract: CompiledTaskContract | PreparedTaskContract,
    binding_roots: Mapping[str, str],
    task_default: str,
    requested_may: str | None,
    workspace_path: str | Path,
) -> _MultiBindingRunStaging:
    """Stage a multi-binding run's per-binding permission surface (Lane C, LC-3f).

    Joins the signature's per-parameter GitRepo grants (LC-3a/b) to the run's named bindings,
    resolves the per-binding authority decision (LC-3c/d — the S1 ceiling expansion + the S2
    non-collapsing view), and produces both root representations a run needs: the absolute
    ``BindingRootGrant`` sequence for the jail install seam, and the working-path-relative
    ``ConfinedBindingAuthority`` tuple for per-binding handle injection (by parameter name).

    Fails closed on any orphan (the join), any dropped binding (the clamp), or any bound root that
    does not relativize to a sub-root strictly inside the working path. Reads authority only via
    ``repo_authority_by_binding()``, never the run-wide scalar, so the S2 tripwire never fires here.

    Called from the live multi-binding run-start path (``run(bindings=...)`` routes here); the
    LC-3-era fence has been removed. Also exercised directly by the LC-3 grant-capture tests.
    """
    grants_by_param = _workspace_gitrepo_grants_by_param_contract(contract)
    joined = _join_bindings_to_grants(binding_roots=binding_roots, grants_by_param=grants_by_param)
    decision, binding_grants = resolve_per_binding_authority(
        task_default=task_default, requested_may=requested_may, joined=joined
    )
    authority_by_binding = decision.repo_authority_by_binding()
    binding_authorities = tuple(
        ConfinedBindingAuthority(
            param=name,
            binding=name,
            authority=authority_by_binding[name],
            root=_relativize_bound_root(root, workspace_path=workspace_path),
        )
        for name, root, _grant in joined
    )
    return _MultiBindingRunStaging(
        decision=decision,
        binding_grants=tuple(binding_grants),
        binding_authorities=binding_authorities,
    )


def _selected_payload_with_head(mg: VcsCore, binding: str) -> tuple[Mapping[str, object] | None, str | None]:
    reader = getattr(mg, "read_selected_binding_revision_with_head", None)
    if callable(reader):
        selected = reader(binding)
        if selected is None:
            return None, None
        return selected.payload, selected.head
    payload = mg.read_selected_binding_revision(binding)
    return payload, None


def _selected_task_ledger_payload_with_head(mg: VcsCore) -> tuple[JsonObject, str | None]:
    payload, head = _selected_payload_with_head(mg, TASK_LEDGER_BINDING)
    return _task_ledger_payload(payload), head


def _coerce_declared_dependencies(
    value: Mapping[str, DeclaredDependencyInput] | None,
) -> dict[str, DeclaredTaskDependency]:
    if value is None:
        return {}
    out: dict[str, DeclaredTaskDependency] = {}
    for alias, raw in value.items():
        if not isinstance(alias, str) or not alias:
            raise TaskRegistrationError("declared dependency aliases must be non-empty strings")
        if "." in alias:
            raise TaskRegistrationError(
                f"declared dependency alias {alias!r} must not contain '.'; it is the reserved alias-path separator"
            )
        if isinstance(raw, DeclaredTaskDependency):
            dependency = raw
        elif isinstance(raw, str):
            dependency = DeclaredTaskDependency(task_id=raw)
        elif isinstance(raw, Mapping):
            task_id = raw.get("task_id")
            selector = raw.get("selector", "active")
            if not isinstance(task_id, str) or not task_id:
                raise TaskRegistrationError(f"declared dependency {alias!r} requires a non-empty task_id")
            if not isinstance(selector, str) or not selector:
                raise TaskRegistrationError(f"declared dependency {alias!r} requires a non-empty selector")
            dependency = DeclaredTaskDependency(task_id=task_id, selector=selector)
        else:
            raise TaskRegistrationError("declared dependency values must be strings, objects, or dependencies")
        out[alias] = dependency
    return out


def _task_resolution_record(
    *,
    task_ref: str,
    task: PreparedTaskVersion,
    reason: str,
    task_ledger_head: str | None,
    parent_run_ref: str | None = None,
    requester_task_id: str | None = None,
    requester_task_version: str | None = None,
    declared_alias: str | None = None,
    launch_surface: LaunchSurfaceValue = "python",
    metadata: Mapping[str, object] | None = None,
) -> TaskResolutionRecord:
    if task_ledger_head is None:
        raise RunStartError("cannot resolve a task without a selected task-ledger head")
    return TaskResolutionRecord(
        resolution_id=f"task-resolution-{uuid.uuid4().hex[:12]}",
        reason=reason,
        requested_ref=task_ref,
        task_ledger_head=task_ledger_head,
        task_lock=task.lock,
        parent_run_ref=parent_run_ref,
        requester_task_id=requester_task_id,
        requester_task_version=requester_task_version,
        declared_alias=declared_alias,
        launch_surface=launch_surface,
        resolved_at=_utc_now(),
        metadata=dict(metadata or {}),
    )


def _default_resolution_reason(launch_surface: str) -> str:
    if launch_surface in {"cli", "sdk"}:
        return launch_surface
    return "run_start"


def _started_task_execution_record(
    executor: TaskExecutorDescriptor,
    request: _TaskExecutionRecordRequest,
) -> TaskExecutionRecord:
    metadata: JsonObject = dict(request.metadata or {})
    return TaskExecutionRecord(
        execution_id=f"task-execution-{uuid.uuid4().hex[:12]}",
        run_ref=request.run_ref,
        executor_kind=executor.executor_kind,
        executor_id=executor.executor_id,
        executor_policy=executor.executor_policy,
        call_kind="root_run",
        status="started",
        task_lock=request.task_lock,
        started_at=_utc_now(),
        resolution_id=request.resolution_id,
        metadata=metadata,
    )


def _completed_task_execution_record(record: TaskExecutionRecord) -> TaskExecutionRecord:
    return replace(record, status="completed", finished_at=_utc_now())


def _failed_task_execution_record(record: TaskExecutionRecord, exc: BaseException) -> TaskExecutionRecord:
    return replace(
        record,
        status="failed",
        finished_at=_utc_now(),
        error=_exception_error_evidence(exc),
    )


def _exception_error_evidence(exc: BaseException) -> JsonObject:
    if (confined_failure := _confined_task_execution_failure(exc)) is not None:
        return confined_failure.evidence()
    return {"type": type(exc).__name__, "message": str(exc)}


def _run_enforcement_for_task_executions(
    executions: tuple[TaskExecutionRecord, ...],
    *,
    fallback: RunEnforcement,
) -> RunEnforcement:
    if any(execution.metadata.get("launch_confined_attempted") is True for execution in executions):
        return "jail"
    return fallback


def _run_execution_evidence_for_task_executions(
    evidence: RunExecutionEvidence,
    executions: tuple[TaskExecutionRecord, ...],
) -> RunExecutionEvidence:
    if any(execution.metadata.get("launch_confined_attempted") is True for execution in executions):
        return replace(evidence, enforcement_basis="launch_confined_attempted")
    if evidence.resolved_placement == "jail":
        return replace(evidence, enforcement_basis="prelaunch_advisory")
    return evidence


def _canonical_digest(value: object) -> str:
    return canonical_digest(value)


def _task_ledger_payload(payload: Mapping[str, object] | None) -> JsonObject:
    if payload is None:
        return {"schema": TASK_LEDGER_SCHEMA, "tasks": {}}
    if payload.get("schema") != TASK_LEDGER_SCHEMA:
        raise TaskRegistrationError(f"unsupported task ledger schema: {payload.get('schema')!r}")
    tasks = payload.get("tasks", {})
    if not isinstance(tasks, Mapping):
        raise TaskRegistrationError("task ledger payload field 'tasks' must be an object")
    return {"schema": TASK_LEDGER_SCHEMA, "tasks": {str(key): list(value) for key, value in tasks.items()}}


def _run_ledger_payload(payload: Mapping[str, object] | None) -> JsonObject:
    try:
        return run_ledger_payload(payload)
    except Exception as exc:
        raise RunStartError(str(exc)) from exc


def _next_version(existing_versions: tuple[PreparedTaskVersion, ...]) -> str:
    max_version = 0
    for version in existing_versions:
        if version.version.startswith("v") and version.version[1:].isdigit():
            max_version = max(max_version, int(version.version[1:]))
    return f"v{max_version + 1}"


def _default_trace_store_path(workspace_path: Path | None) -> Path:
    from shepherd_dialect.host_bootstrap import workspace_repository

    if workspace_path is None:
        raise WorkspaceControlError("a detached workspace requires a verified trace location")
    return workspace_repository(workspace_path) / "shepherd" / "trace.sqlite"


def _utc_now() -> str:
    return utc_now()
