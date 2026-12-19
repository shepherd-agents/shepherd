from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from vcs_core.spi import ConfinementSpec

from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract
from shepherd_dialect.workspace_control.prepared_execution import PreparedRootTaskProvider
from shepherd_dialect.workspace_control.task_values import encode_call, encode_value

RUNNER = Path(__file__).parents[1] / "src/shepherd_dialect/workspace_control/_prepared_task_runner.py"
READ_ONLY = ConfinementSpec.read_only()


def _request(tmp_path, source, *, kwargs=None, handles=None):
    task = tmp_path / "task"
    task.mkdir()
    (task / "work.py").write_text(source)
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "schema": "shepherd.prepared_task_execution.v2",
                "import_paths": [str(task)],
                "entrypoint": {"module": "work", "qualname": "work"},
                "call": json.loads(encode_call((), kwargs or {})),
                "handles": handles or [],
            }
        )
    )
    return request


def test_prepared_runner_returns_tagged_structural_value(tmp_path):
    request = _request(
        tmp_path, "def work(value: int = 1) -> dict[str, int]: return {'answer': value + 1}\n", kwargs={"value": 4}
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["value"]["value"] == {
        "type": "map",
        "items": [["answer", {"type": "int", "value": 5}]],
    }


def test_prepared_runner_enforces_readonly_handle_before_syscall_jail(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    request = _request(
        tmp_path,
        "def work(repo): repo.write('changed.txt', b'bad'); return 1\n",
        kwargs={"repo": None},
        handles=[{"parameter": "repo", "slot": "repo", "root": str(workspace), "writable": False, "binding": "docs"}],
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "not permitted" in result.stderr
    assert not (workspace / "changed.txt").exists()


@pytest.mark.parametrize("writable", [False, True])
def test_prepared_handle_reports_its_issued_binding_and_authority(tmp_path, writable):
    request = _request(
        tmp_path,
        "def work(repo): return {'binding': repo.binding, 'authority': sorted(repo.authority)}\n",
        kwargs={"repo": None},
        handles=[{"parameter": "repo", "slot": "repo", "root": str(tmp_path), "writable": writable, "binding": "docs"}],
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    from shepherd_dialect.workspace_control.task_values import TaskValue

    assert TaskValue.from_json(json.loads(result.stdout)["value"]).decode() == {
        "binding": "docs",
        "authority": ["read", "write"] if writable else ["read"],
    }


def test_prepared_runner_injects_distinct_named_binding_roots(tmp_path):
    work = tmp_path / "workspace"
    (work / "docs").mkdir(parents=True)
    (work / "backend").mkdir()
    request = _request(
        tmp_path,
        "def work(docs, backend) -> dict[str, str]:\n"
        "    backend.write('candidate.py', b'# fix\\n')\n"
        "    return {'docs': docs.binding, 'backend': backend.binding}\n",
        kwargs={"docs": None, "backend": None},
        handles=[
            {"parameter": "docs", "slot": "docs", "root": str(work / "docs"), "writable": False, "binding": "docs"},
            {
                "parameter": "backend",
                "slot": "backend",
                "root": str(work / "backend"),
                "writable": True,
                "binding": "backend",
            },
        ],
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    from shepherd_dialect.workspace_control.task_values import TaskValue

    assert TaskValue.from_json(json.loads(result.stdout)["value"]).decode() == {
        "docs": "docs",
        "backend": "backend",
    }
    assert (work / "backend/candidate.py").read_bytes() == b"# fix\n"
    assert not (work / "candidate.py").exists()


def test_prepared_runner_refuses_readonly_named_binding_write(tmp_path):
    work = tmp_path / "workspace"
    (work / "docs").mkdir(parents=True)
    (work / "backend").mkdir()
    request = _request(
        tmp_path,
        "def work(docs, backend) -> None:\n    docs.write('forbidden.md', b'nope')\n",
        kwargs={"docs": None, "backend": None},
        handles=[
            {"parameter": "docs", "slot": "docs", "root": str(work / "docs"), "writable": False, "binding": "docs"},
            {
                "parameter": "backend",
                "slot": "backend",
                "root": str(work / "backend"),
                "writable": True,
                "binding": "backend",
            },
        ],
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert json.loads(result.stderr)["type"] == "PermissionError"
    assert not (work / "docs/forbidden.md").exists()


def test_prepared_runner_refuses_duplicate_named_handle_slot(tmp_path):
    work = tmp_path / "workspace"
    work.mkdir()
    request = _request(
        tmp_path,
        "def work(repo) -> None: return None\n",
        kwargs={"repo": None},
        handles=[
            {"parameter": "repo", "slot": "repo", "root": str(work), "writable": False, "binding": "docs"},
            {"parameter": "repo", "slot": "repo", "root": str(work), "writable": True, "binding": "backend"},
        ],
    )
    result = subprocess.run([sys.executable, str(RUNNER), str(request)], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "duplicate handle slot" in json.loads(result.stderr)["message"]


def _provider_case(
    tmp_path, source="def work(value: int) -> int: return value + 1\n", *, declaration=None, kwargs=None
):
    image = tmp_path / "image"
    (image / "runtime/bin").mkdir(parents=True)
    (image / "runtime/lib").mkdir()
    (image / "packages").mkdir()
    (image / "task").mkdir()
    (image / "runtime/bin/python").symlink_to(sys.executable)
    (image / "runtime/lib/python").symlink_to(sysconfig.get_path("stdlib"), target_is_directory=True)
    package = Path(__file__).parents[1] / "src/shepherd_dialect"
    shutil.copytree(package, image / "packages/shepherd_dialect")
    (image / "task/work.py").write_text(source)

    class Artifact:
        def to_json(self):
            return {
                "launch": {
                    "interpreter": "runtime/bin/python",
                    "import_paths": ["packages", "task", "runtime/lib/python", "runtime/lib/python/lib-dynload"],
                },
                "entrypoint": {"module": "work", "qualname": "work"},
                "platform": {"os": "darwin"},
                "environment": {},
            }

    class Manifest:
        def __init__(self, paths):
            self.paths = paths

        def entries(self):
            return [{"path": path} for path in self.paths]

    class Admission:
        contract = PreparedTaskContract.from_json(
            {
                "schema": "shepherd.task_contract.v4",
                "value_schema": "shepherd.task_value.v1",
                "parameters": [
                    {
                        "name": "value",
                        "kind": "positional_or_keyword",
                        "annotation": {
                            "schema": "shepherd.type_node.v3",
                            "kind": "name",
                            "symbol": "builtins.int",
                        },
                        "has_default": False,
                    }
                ],
                "return_type": {
                    "schema": "shepherd.type_node.v3",
                    "kind": "name",
                    "symbol": "builtins.int",
                },
                "docstring": "",
                "intrinsic_policy": {},
            }
        )
        artifact = Artifact()
        closed = False
        manifests = (
            Manifest(("packages", "runtime/bin/python", "runtime/lib/python", "runtime/lib/python/lib-dynload")),
            Manifest(("task",)),
        )

        @contextmanager
        def materialized_split(self):
            yield SimpleNamespace(root=image, lock_fd=-1), image

        def close(self):
            self.closed = True

    class Execution:
        working_path = tmp_path / "workspace"

        def launch_confined(self, command, _confinement, *, env=None):
            self.working_path.mkdir(exist_ok=True)
            return subprocess.run(
                command,
                cwd=self.working_path,
                env={**os.environ, **(env or {})},
                capture_output=True,
                text=True,
                check=False,
            )

    admission = Admission()
    if declaration is not None:
        admission.contract = declaration
    provider = PreparedRootTaskProvider(admission, {"value": 4} if kwargs is None else kwargs, ())
    return provider, admission, Execution()


def test_prepared_provider_launches_materialized_captured_runtime(tmp_path):
    provider, admission, execution = _provider_case(tmp_path)
    with closing(admission):
        outcome = provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)
        assert not admission.closed  # Composition owns custody beyond the provider call.
    assert outcome["result"] == 5
    assert admission.closed


def test_prepared_provider_preserves_child_refusal_evidence(tmp_path):
    from shepherd_dialect.workspace_control._confined_task_executor import ConfinedTaskExecutionError

    provider, admission, execution = _provider_case(
        tmp_path, "def work(value: int) -> int: raise PermissionError('denied')\n"
    )
    with closing(admission), pytest.raises(ConfinedTaskExecutionError, match="PermissionError") as caught:
        provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)
    assert caught.value.phase == "body_refused"
    assert caught.value.monitor_established is True
    assert caught.value.evidence() == {
        "type": "PermissionError",
        "message": "prepared task refused (PermissionError): denied",
    }


@pytest.mark.parametrize(
    "confinement",
    [
        object(),
        SimpleNamespace(writable_roots=None),
        SimpleNamespace(writable_roots=["/tmp/grant"]),
        SimpleNamespace(writable_roots=("",)),
        SimpleNamespace(writable_roots=(7,)),
    ],
    ids=["missing", "none", "list", "empty-path", "not-a-path"],
)
def test_a_malformed_confinement_refuses_before_launch(tmp_path, confinement):
    """A confinement without a well-formed writable-grant field is refused, not read as no grants."""
    provider, admission, execution = _provider_case(tmp_path)
    launched = []
    execution.launch_confined = lambda *args, **_kwargs: launched.append(args)
    with closing(admission), pytest.raises(PermissionError, match=r"writable-grant field|tuple of non-empty paths"):
        provider.execute(None, None, None, {}, execution=execution, confinement=confinement)
    assert launched == []


@pytest.mark.parametrize(
    "raw",
    [
        '{"schema":"shepherd.prepared_task_result.v1","status":"ok"}',
        '{"schema":"shepherd.prepared_task_result.v1","status":"failed","value":17}',
        '{"schema":"shepherd.prepared_task_result.v1","status":"ok","value":17,"extra":true}',
        '{"schema":"shepherd.prepared_task_result.v1","status":"ok","status":"ok","value":17}',
        '{"schema":"shepherd.prepared_task_result.v1","status":"ok","value":1e999}',
    ],
)
def test_prepared_provider_refuses_malformed_child_result(tmp_path, raw):
    provider, admission, execution = _provider_case(tmp_path)
    execution.launch_confined = lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=raw, stderr="")
    with closing(admission), pytest.raises((TypeError, ValueError)):
        provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)


@pytest.mark.parametrize("case", ["scalar", "ordered_mutable", "positional_collision", "result_mismatch"])
def test_provider_uses_recorded_invocation_in_real_child(tmp_path, case):
    provider, admission, execution = _provider_case(tmp_path, kwargs={})
    declaration = admission.contract.to_json()
    parameter = declaration["parameters"][0]
    parameter.update(has_default=True, default=encode_value(10))
    source = "def work(value: int = 99) -> int: return value\n"
    expected = 10
    if case == "ordered_mutable":
        parameter["annotation"]["symbol"] = "builtins.dict"
        parameter["default"] = encode_value({"z": [1], "a": [2]})
        declaration["return_type"]["symbol"] = "builtins.str"
        source = "def work(value=None):\n    value['z'].append(3)\n    return ''.join(value) + str(value['z'])\n"
        expected = "za[1, 3]"
    elif case == "positional_collision":
        parameter["kind"] = "positional_only"
        declaration["parameters"].append(
            {
                "name": "options",
                "kind": "variadic_keyword",
                "has_default": False,
                "annotation": {"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "builtins.str"},
            }
        )
        declaration["return_type"]["symbol"] = "builtins.str"
        provider.kwargs = {"value": "hello"}
        source = "def work(value=99, /, **options): return str(value) + options['value']\n"
        expected = "10hello"
    elif case == "result_mismatch":
        source = "def work(value=99): return 'wrong'\n"
    admission.contract = PreparedTaskContract.from_json(declaration)
    (tmp_path / "image/task/work.py").write_text(source)
    with closing(admission):
        if case == "result_mismatch":
            with pytest.raises(ValueError, match="result violates"):
                provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)
        else:
            assert (
                provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)["result"] == expected
            )
            if case == "ordered_mutable":
                execution.working_path.rmdir()
                assert (
                    provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)["result"]
                    == expected
                )
    assert admission.closed


def test_provider_invalid_input_does_not_launch(tmp_path):
    provider, admission, execution = _provider_case(tmp_path, kwargs={"value": "wrong"})
    with closing(admission), pytest.raises(ValueError, match="argument violates"):
        provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)
    assert admission.closed
    assert not execution.working_path.exists()


@pytest.mark.parametrize("kind", ["positional_only", "positional_or_keyword", "keyword_only"])
@pytest.mark.parametrize("root", ["", "nested", "../escape"])
def test_provider_injects_authorized_handle_in_canonical_slot(tmp_path, kind, root):
    provider, admission, execution = _provider_case(tmp_path, kwargs={})
    contract = admission.contract.to_json()
    annotation = {
        "schema": "shepherd.type_node.v3",
        "kind": "annotated",
        "args": [{"schema": "shepherd.type_node.v3", "kind": "name", "symbol": "shepherd.GitRepo"}],
        "metadata": [{"kind": "gitrepo_grant", "profile": "readonly"}],
    }
    contract["parameters"] = [
        {
            "name": "repo",
            "kind": kind,
            "has_default": False,
            "annotation": annotation,
            "grant": {
                "schema": "shepherd.workspace-control.gitrepo-grant.v1",
                "grant_ref": "signature:repo",
                "clauses": [{"binding_ref": "workspace", "mutates": False}],
            },
        }
    ]
    contract["intrinsic_policy"] = {"may_default": "ReadOnly"}
    admission.contract = PreparedTaskContract.from_json(contract)
    parameters = "repo, /" if kind == "positional_only" else "*, repo" if kind == "keyword_only" else "repo"
    (tmp_path / "image/task/work.py").write_text(f"def work({parameters}): return int(repo.read('base.txt'))\n")
    execution.working_path.mkdir()
    launch = execution.launch_confined

    def observed_launch(command, confinement, *, env=None):
        bound = execution.working_path / root
        assert bound.is_dir(), "bound root must exist before the independent jail probe"
        (bound / "base.txt").write_text("42")
        return launch(command, confinement, env=env)

    execution.launch_confined = observed_launch
    provider.binding_authorities = (SimpleNamespace(param="repo", root=root, authority="readonly", binding="docs"),)
    with closing(admission):
        if root == "../escape":
            with pytest.raises(ValueError, match="escapes"):
                provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)
            assert not (tmp_path / "escape").exists()
        else:
            assert provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)["result"] == 42


def test_writable_grants_never_reach_the_shared_runtime_or_the_cache_home(tmp_path, monkeypatch) -> None:
    from vcs_core.spi import ConfinementSpec
    from vcs_core.testing import HOST_CACHE_HOME_ENV

    from shepherd_dialect.workspace_control.prepared_execution import refuse_writable_grants_over_shared_runtime

    cache_home = tmp_path / "cache-home"
    cache_home.mkdir()
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(cache_home))
    runtime_root = cache_home / "vcs-core/shared-runtime/generation"
    runtime_root.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    (workspace / "backend").mkdir(parents=True)
    refuse_writable_grants_over_shared_runtime(ConfinementSpec.read_only(), runtime_root)
    refuse_writable_grants_over_shared_runtime(
        ConfinementSpec(writable_roots=(str(workspace / "backend"),)), runtime_root
    )
    for grant in (runtime_root, runtime_root / "runtime", cache_home, cache_home.parent, cache_home / "elsewhere"):
        with pytest.raises(PermissionError, match="shared prepared runtime or the host cache home"):
            refuse_writable_grants_over_shared_runtime(ConfinementSpec(writable_roots=(str(grant),)), runtime_root)


def test_the_provider_launches_with_the_import_order_its_artifact_recorded(tmp_path):
    """A retained artifact runs with the order it recorded, not the order new registrations record."""
    from shepherd_dialect.workspace_control.preparation_runtime import IMPORT_PATHS

    provider, admission, execution = _provider_case(tmp_path)
    launch, seen = execution.launch_confined, []

    def record(command, confinement, *, env=None):
        seen.append(json.loads(command[6]))
        return launch(command, confinement, env=env)

    execution.launch_confined = record
    with closing(admission):
        assert provider.execute(None, None, None, {}, execution=execution, confinement=READ_ONLY)["result"] == 5
    recorded = ["packages", "task", "runtime/lib/python", "runtime/lib/python/lib-dynload"]
    assert seen == [[str(tmp_path / "image" / path) for path in recorded]]
    assert list(IMPORT_PATHS) != recorded
