"""Supported registration ingress and the narrower callable-reference convenience.

Registration accepts canonical ``module:qualname`` strings or explicit submitted source. Raw
callables refuse before acquiring a prepared owner. Callables remain accepted as lookup references
for already selected tasks; that convenience never captures or compiles source.
"""

from __future__ import annotations

import linecache
import textwrap
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from vcs_core import FilesystemSubstrate, MarkerSubstrate, Store, VcsCore, build_builtin_substrate_context
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver

from shepherd_dialect.run_driver import ShepherdRunDriver
from shepherd_dialect.workspace_control import (
    TASK_ARTIFACT_BINDING,
    TASK_LEDGER_BINDING,
    ShepherdRunLedgerDriver,
    ShepherdTaskArtifactDriver,
    ShepherdTaskLedgerDriver,
    ShepherdWorkspace,
    TaskNotFoundError,
    TaskRegistrationError,
)
from shepherd_dialect.workspace_control.identities import coerce_task_ref, task_id_for_callable
from shepherd_dialect.workspace_control.prepared_ingress import TaskRegistrationOutcomeError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


def _make_workspace(root: Path) -> ShepherdWorkspace:
    root.mkdir(parents=True, exist_ok=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store=store, workspace=root)
    mg = VcsCore(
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
    )
    mg.activate()
    mg.exec("filesystem", "write", scope=mg.ground, path="base.txt", content=b"base\n")
    return ShepherdWorkspace(mg, trace_store_path=root / ".vcscore" / "shepherd" / "trace.sqlite", workspace_path=root)


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[ShepherdWorkspace]:
    ws = _make_workspace(tmp_path / "ws")
    try:
        yield ws
    finally:
        ws.close()


@pytest.fixture
def define_in_main() -> Iterator[Callable[[str, str], Callable[..., object]]]:
    """Create a callable-reference fixture with a genuine ``__main__`` identity."""
    import sys

    main_module = sys.modules["__main__"]
    injected: list[str] = []

    def _define(src: str, name: str) -> Callable[..., object]:
        src = textwrap.dedent(src)
        filename = f"<main-sim-{name}>"
        linecache.cache[filename] = (len(src), None, src.splitlines(keepends=True), filename)
        namespace = main_module.__dict__
        before = set(namespace)
        exec(compile(src, filename, "exec"), namespace)
        injected.extend(set(namespace) - before)
        return namespace[name]  # type: ignore[return-value]

    try:
        yield _define
    finally:
        for name in injected:
            main_module.__dict__.pop(name, None)


_MODULE_SOURCE = '''
import functools
import shepherd as sp

def plain_note(repo: sp.May[sp.GitRepo, sp.ReadWrite], text: str) -> None:
    """Plain supported module task."""

def value_task(value: int) -> int:
    return value + 1

def custom_task(value: int) -> int:
    return value

def target(value: int) -> int:
    return value

@functools.wraps(target)
def wrapped(value: int) -> int:
    return target(value)

def factory():
    def local_task(value: int) -> int:
        return value
    return local_task

local_task = factory()
'''


_LOCAL_SOURCE = '''
import shepherd as sp

@sp.task
def decorated_note(repo: sp.May[sp.GitRepo, sp.ReadWrite], text: str) -> None:
    """Framework decoration requires a future qualified adapter."""
'''


@pytest.fixture
def hero_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    module_dir = tmp_path / "mod"
    module_dir.mkdir()
    (module_dir / "hero_ergo_tasks.py").write_text(_MODULE_SOURCE, encoding="utf-8")
    (module_dir / "local_tasks.py").write_text(_LOCAL_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(module_dir))
    import importlib
    import sys

    sys.modules.pop("hero_ergo_tasks", None)
    sys.modules.pop("local_tasks", None)
    importlib.import_module("hero_ergo_tasks")
    return "hero_ergo_tasks"


def _selected_registration_state(workspace: ShepherdWorkspace) -> tuple[object, ...]:
    return (
        workspace.mg.world_oid(),
        workspace.mg.read_selected_binding_revision_with_head(TASK_LEDGER_BINDING),
        workspace.mg.read_selected_binding_revision_with_head(TASK_ARTIFACT_BINDING),
        workspace.tasks.list(),
    )


@pytest.mark.parametrize("method", ["register", "update"])
@pytest.mark.parametrize("shape", ["plain", "decorated", "local", "main"])
def test_callable_registration_refuses_before_prepared_or_selected_state(
    workspace: ShepherdWorkspace,
    hero_module: str,
    define_in_main,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    shape: str,
) -> None:
    """Every raw-callable shape refuses before registration acquires an effect owner."""
    import hero_ergo_tasks

    if shape == "plain":
        source = hero_ergo_tasks.plain_note
    elif shape == "decorated":
        import local_tasks

        source = local_tasks.decorated_note
    elif shape == "main":
        source = define_in_main("def main_task() -> None:\n    pass\n", "main_task")
    else:

        def source() -> None:
            pass

    before = _selected_registration_state(workspace)
    control_root = workspace.workspace_path / ".vcscore/prepared-registration-control"
    configuration = workspace.workspace_path / ".vcscore/prepared-registration.json"
    assert not control_root.exists()
    assert not configuration.exists()

    def unexpected_owner(*, require_runtime: bool = True) -> object:
        del require_runtime
        pytest.fail("callable refusal must not acquire the prepared registration owner")

    monkeypatch.setattr(workspace.tasks, "_prepared_owner", unexpected_owner)
    with pytest.raises(
        TaskRegistrationError,
        match=r"callable registration is unsupported; choose @sp\.agent .*'module:qualname' import path or register_file",
    ):
        if method == "register":
            workspace.tasks.register(source)  # type: ignore[arg-type]
        else:
            workspace.tasks.update(
                "existing.task",
                source,  # type: ignore[arg-type]
                base_version="v1",
                produced_by_run="run-1",
                source_identity="not-a-valid-source-identity",
            )

    assert _selected_registration_state(workspace) == before
    assert not control_root.exists()
    assert not configuration.exists()


@pytest.mark.prepared_native
def test_module_import_path_registers_and_callable_queries_resolve(workspace, hero_module) -> None:
    import hero_ergo_tasks

    version = workspace.tasks.register("hero_ergo_tasks:plain_note").definition
    assert version.task_id == "hero_ergo_tasks.plain_note"
    assert workspace.tasks.get(hero_ergo_tasks.plain_note).lock == version.lock
    assert workspace.tasks.resolve(hero_ergo_tasks.plain_note) == version.lock
    assert workspace.tasks.task(hero_ergo_tasks.plain_note).definition.lock == version.lock


@pytest.mark.prepared_native
def test_explicit_source_registers_a_standalone_declaration(workspace) -> None:
    version = workspace.tasks.register_source(
        task_id="standalone.note",
        module="standalone_note",
        source_text="def note(value: str) -> str:\n    return value\n",
        entrypoint="note",
    ).definition
    assert version.task_id == "standalone.note"
    assert version.import_path == "standalone_note:note"
    assert "shepherd.derived_from_callable" not in version.metadata


@pytest.mark.prepared_native
def test_decorated_wrapped_and_local_module_declarations_refuse(workspace, hero_module) -> None:
    for module, name in (
        ("local_tasks", "decorated_note"),
        ("hero_ergo_tasks", "wrapped"),
        ("hero_ergo_tasks", "local_task"),
    ):
        with pytest.raises(TaskRegistrationOutcomeError):
            workspace.tasks.register(f"{module}:{name}")
        assert workspace.tasks.get(f"{module}.{name}") is None


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_registered_callable_reference_runs_the_selected_import_path(workspace, hero_module) -> None:
    import hero_ergo_tasks

    version = workspace.tasks.register("hero_ergo_tasks:value_task").definition
    run = workspace.run(hero_ergo_tasks.value_task, args={"value": 4}, placement="jail")
    assert run.status == "retained"
    execution = run.record.task_executions[0]
    assert execution.status == "completed"
    assert execution.task_lock == version.lock
    assert execution.metadata["runtime_provider"] == "prepared"


def test_task_id_for_callable_matches_default_lookup_identity(hero_module: str) -> None:
    import hero_ergo_tasks
    import local_tasks

    assert task_id_for_callable(local_tasks.decorated_note) == "local_tasks.decorated_note"
    assert coerce_task_ref(hero_ergo_tasks.plain_note) == "hero_ergo_tasks.plain_note"


def test_run_unregistered_callable_has_supported_registration_remedy(
    workspace: ShepherdWorkspace, define_in_main
) -> None:
    fn = define_in_main("def never(value: int) -> int:\n    return value\n", "never")
    with pytest.raises(TaskNotFoundError) as failure:
        workspace.run(fn, args={"value": 1})
    message = str(failure.value)
    assert "ws.tasks.register('module:qualname')" in message
    assert "ws.tasks.register_source(...)" in message
    assert "ws.tasks.register(the_task)" not in message


@pytest.mark.prepared_native
def test_callable_lookup_of_custom_id_names_the_explicit_string_remedy(workspace, hero_module) -> None:
    import hero_ergo_tasks

    workspace.tasks.register("hero_ergo_tasks:custom_task", task_id="custom.artifact")
    with pytest.raises(TaskNotFoundError, match=r"explicit `task_id=`.*run with that id string"):
        workspace.run(hero_ergo_tasks.custom_task, args={"value": 1})


@pytest.mark.parametrize(
    ("method", "fields"),
    [
        (method, fields)
        for method in ("register", "update")
        for fields in (("produced_by_run",), ("source_identity",), ("produced_by_run", "source_identity"))
    ]
    + [(method, ("produced_by_run",)) for method in ("register_source", "update_source")],
)
@pytest.mark.parametrize("plausible", [False, True])
def test_run_producer_fields_refuse_before_source_or_owner(
    workspace, hero_module, monkeypatch, method, fields, plausible
):
    from shepherd_dialect.workspace_control import prepared_ingress
    from shepherd_dialect.workspace_control import workspace as facade

    before = _selected_registration_state(workspace)
    forbidden = Mock(side_effect=AssertionError("producer attribution reached source, run lookup, or owner"))
    monkeypatch.setattr(prepared_ingress, "capture_import_path", forbidden)
    monkeypatch.setattr(prepared_ingress, "capture_source_text", forbidden)
    monkeypatch.setattr(workspace.tasks, "_prepared_owner", forbidden)
    monkeypatch.setattr(facade, "get_run", forbidden)
    values = {
        "produced_by_run": "run-producer" if plausible else "",
        "source_identity": "world:" + "a" * 40 + ":path:work.py" if plausible else "",
    }
    kwargs = {key: values[key] for key in fields}
    if method.startswith("update"):
        kwargs["base_version"] = "v1"
    if method.endswith("_source"):
        kwargs.update(module="work", source_text="def work(): pass" if plausible else "", entrypoint="work")
    else:
        kwargs["source"] = "hero_ergo_tasks:value_task" if plausible else "bad:import:path"
    with pytest.raises(TaskRegistrationError, match=r"producer attribution .* unsupported"):
        getattr(workspace.tasks, method)(task_id="work", **kwargs)
    forbidden.assert_not_called()
    assert _selected_registration_state(workspace) == before
    assert not (workspace.workspace_path / ".vcscore/prepared-registration.json").exists()


@pytest.mark.parametrize("option", ["--source-identity", "--produced-by-run"])
def test_register_cli_does_not_admit_run_attribution(monkeypatch, option):
    from click.testing import CliRunner

    from shepherd_dialect import cli

    forbidden = Mock(side_effect=AssertionError("unsupported option reached workspace"))
    monkeypatch.setattr(cli, "_open_workspace", forbidden)
    result = CliRunner().invoke(cli.task_register, ["bad:import:path", option, "anything"])
    assert result.exit_code == 2
    assert f"No such option: {option}" in result.output
    forbidden.assert_not_called()
