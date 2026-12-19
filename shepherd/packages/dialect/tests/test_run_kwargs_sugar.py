"""Task arguments use keyword sugar without weakening run-option boundaries.

Positive execution registers explicit source and runs by task identity. Pure contract tests own the
call-shape grammar that does not require preparation: ``args=`` equivalence, duplicate rejection,
reserved-option shadowing, and handle parameters being excluded from ordinary task values.
"""

from __future__ import annotations

import inspect
import textwrap
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from test_register_ergonomics import _make_workspace

from shepherd_dialect.workspace_control import ShepherdWorkspace, WorkspaceControlError
from shepherd_dialect.workspace_control.task_contracts import compile_task_contract_from_source
from shepherd_dialect.workspace_control.task_handles import WorkspaceTask
from shepherd_dialect.workspace_control.workspace import _task_value_param_names

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[ShepherdWorkspace]:
    ws = _make_workspace(tmp_path / "ws")
    try:
        yield ws
    finally:
        ws.close()


_WRITE_NOTE = '''
import shepherd as sp

def write_note(repo: sp.GitRepo, topic: str,
               output_path: str, output_text: str) -> None:
    """Write one note about `topic` into the repository."""
    repo.write(output_path, output_text.encode())
'''

_UNANNOTATED_REPO = '''
def unannotated_repo(repo, output_path: str, output_text: str) -> None:
    """Unannotated repo is an ordinary value parameter, not a workspace handle."""
'''

_SHADOWING = '''
import shepherd as sp

def shadowing(repo: sp.GitRepo, runtime: str,
              output_path: str, output_text: str) -> None:
    """A task whose `runtime` value parameter shadows the run option."""
    repo.write(output_path, output_text.encode())
'''

_SHADOWING_REPO = '''
import shepherd as sp

def shadow_repo(target: sp.GitRepo, repo: str,
                output_path: str, output_text: str) -> None:
    """A task whose `repo` value parameter shadows the run option."""
    target.write(output_path, output_text.encode())
'''

_SHADOWING_BINDINGS = '''
import shepherd as sp

def shadow_bindings(target: sp.GitRepo, bindings: str,
                    output_path: str, output_text: str) -> None:
    """A task whose `bindings` value parameter shadows the run option."""
    target.write(output_path, output_text.encode())
'''

_SHADOWING_ARGS = '''
import shepherd as sp

def shadow_args(target: sp.GitRepo, args: str,
                output_path: str, output_text: str) -> None:
    """A task whose `args` value parameter shadows the run option."""
    target.write(output_path, output_text.encode())
'''


def _register(workspace: ShepherdWorkspace, source: str, name: str) -> str:
    version = workspace.tasks.register_source(
        task_id=f"kwargs.{name}",
        module=f"kwargs_{name}",
        source_text=textwrap.dedent(source),
        entrypoint=name,
    ).definition
    return version.task_id


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_keyword_task_args_run_and_settle(workspace: ShepherdWorkspace) -> None:
    task_id = _register(workspace, _WRITE_NOTE, "write_note")
    run = workspace.run(
        task_id,
        repo=workspace.git_repo(),
        topic="shepherd",
        output_path="NOTE.txt",
        output_text="hello from kwargs\n",
        placement="jail",
    )
    output = run.output()
    assert output.changeset().inspect()["changed_paths"] == ["NOTE.txt"]
    assert output.read_text("NOTE.txt") == "hello from kwargs\n"
    output.select()


def test_task_facade_forwards_keyword_values_to_workspace() -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    expected = object()
    repo = object()

    def run(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        return expected

    task = WorkspaceTask(SimpleNamespace(run=run), "kwargs.write_note")
    actual = task.run(  # type: ignore[arg-type]
        repo=repo,
        topic="shepherd",
        output_path="NOTE.txt",
        output_text="via task facade\n",
        placement="jail",
    )

    assert actual is expected
    assert calls == [
        (
            (task.ref,),
            {
                "repo": repo,
                "bindings": None,
                "args": None,
                "placement": "jail",
                "topic": "shepherd",
                "output_path": "NOTE.txt",
                "output_text": "via task facade\n",
            },
        )
    ]


def test_args_mapping_escape_hatch_matches_keyword_values() -> None:
    values = {"topic": "x", "output_path": "NOTE.txt", "output_text": "via args mapping\n"}
    assert _resolve_args(_WRITE_NOTE, "write_note", args=values) == values
    assert _resolve_args(_WRITE_NOTE, "write_note", task_args=values) == values


def _resolve_args(source: str, name: str, **options):
    """Exercise the call-shape owner with a real contract and no execution fixture."""
    contract = compile_task_contract_from_source(module_name="test_run_kwargs_sugar", qualname=name, source_text=source)
    owner = SimpleNamespace(_contract_for_ref=lambda _ref: contract)
    supplied = {
        name: inspect.signature(ShepherdWorkspace.run).parameters[name].default
        for name in ("repo", "bindings", "args", "may", "placement", "runtime")
    }
    supplied["task_args"] = {}
    supplied.update(options)
    return ShepherdWorkspace._resolve_run_task_args(owner, "task", **supplied)


def test_duplicate_key_between_args_and_kwargs_refused() -> None:
    with pytest.raises(WorkspaceControlError, match="both in args= and as keyword"):
        _resolve_args(_WRITE_NOTE, "write_note", args={"topic": "a"}, task_args={"topic": "b"})


def test_shadow_name_refused_with_args_remedy() -> None:
    with pytest.raises(WorkspaceControlError, match=r"shadow reserved run option.*args=\{"):
        _resolve_args(_SHADOWING, "shadowing", runtime="oops")


def test_shadow_name_disambiguated_via_args() -> None:
    assert _resolve_args(_SHADOWING, "shadowing", args={"runtime": "a-value"}, runtime={"provider": "static"}) == {
        "runtime": "a-value"
    }


def test_repo_value_param_shadow_refused_with_args_remedy() -> None:
    with pytest.raises(WorkspaceControlError, match=r"shadow reserved run option.*args=\{"):
        _resolve_args(_SHADOWING_REPO, "shadow_repo", repo=object())


def test_repo_value_param_disambiguated_via_args() -> None:
    assert _resolve_args(_SHADOWING_REPO, "shadow_repo", repo=object(), args={"repo": "value"}) == {"repo": "value"}


def test_args_value_param_shadow_refused_with_args_remedy() -> None:
    with pytest.raises(WorkspaceControlError, match=r"shadow reserved run option.*args=\{"):
        _resolve_args(_SHADOWING_ARGS, "shadow_args", args={"output_path": "A.txt"})


def test_args_must_be_mapping() -> None:
    with pytest.raises(WorkspaceControlError, match="args= must be a mapping"):
        _resolve_args(_WRITE_NOTE, "write_note", args="topic=bad")


def test_unpassed_shadow_option_does_not_false_fire() -> None:
    assert _resolve_args(_SHADOWING, "shadowing", task_args={"output_text": "s"}) == {"output_text": "s"}


def test_handle_param_is_excluded_from_value_params() -> None:
    contract = compile_task_contract_from_source(
        module_name="test_run_kwargs_sugar",
        qualname="write_note",
        source_text=_WRITE_NOTE,
    )
    names = _task_value_param_names(contract)
    assert names == {"topic", "output_path", "output_text"}
    assert "repo" not in names


def test_unannotated_repo_param_is_a_value_param() -> None:
    contract = compile_task_contract_from_source(
        module_name="test_run_kwargs_sugar",
        qualname="unannotated_repo",
        source_text=_UNANNOTATED_REPO,
    )
    names = _task_value_param_names(contract)
    assert names == {"repo", "output_path", "output_text"}


def test_unannotated_repo_value_refuses_with_annotation_remedy() -> None:
    with pytest.raises(WorkspaceControlError, match="annotate it as GitRepo"):
        _resolve_args(
            _UNANNOTATED_REPO,
            "unannotated_repo",
            repo=object(),
            task_args={"output_path": "R.txt", "output_text": "r\n"},
        )


def test_run_signature_is_keyword_task_args_with_positional_only_ref() -> None:
    sig = inspect.signature(ShepherdWorkspace.run)
    assert sig.parameters["task_ref"].kind is inspect.Parameter.POSITIONAL_ONLY
    assert any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    task_sig = inspect.signature(WorkspaceTask.run)
    assert any(p.kind is inspect.Parameter.VAR_KEYWORD for p in task_sig.parameters.values())
