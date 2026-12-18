"""Verify job selection and refusal of incomplete installation evidence."""

# ruff: noqa: INP001
from __future__ import annotations

import json
import runpy
from collections import Counter
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

HERE = Path(__file__).parent
RUN = runpy.run_path(str(HERE / "qualify.py"))
WORKFLOWS = HERE.parents[1] / ".github/workflows"


def _receipt(backend: str) -> dict:
    origins = ("first", "captured", "chosen", "caller", "local", "successor")
    return {
        "identity": {"id": "ws-" + "1" * 32},
        "fresh": "ws-" + "3" * 32,
        "carrier": "CopyCarrierBackend" if backend == "copy" else "ClonefileCarrierBackend",
        "attachment_id": "att-" + "2" * 32,
        "attempt_id": "restore-" + "2" * 32,
        **{name: f"run-{index:012x}" for index, name in enumerate(origins)},
    }


def test_reused_path_needs_an_independent_workspace() -> None:
    """A new initialization at the former path cannot adopt the previous identity."""
    receipt = _receipt("copy")
    receipt["fresh"] = receipt["identity"]["id"]
    with pytest.raises(RuntimeError, match="separate workspace"):
        RUN["_restore_result"](json.dumps(receipt), backend="copy")


def test_native_filesystem_proof() -> None:
    """Require unskipped probe and consumer commands for both distribution jobs."""
    for file, key in (("ci.yml", "installed"), ("release-build.yml", "build")):
        job = yaml.safe_load((WORKFLOWS / file).read_text())["jobs"][key]
        assert "continue-on-error" not in job
        steps = [step for step in job["steps"] if "run" in step]
        lines = "\n".join(step["run"] for step in steps)
        assert lines.index("qualify.py filesystems") < lines.index("qualify.sh dist")
        assert all("continue-on-error" not in step and "if" not in step for step in steps)
        if key == "installed":
            assert "if" not in job
            assert lines.index("qualify.py filesystems") < lines.index("build.py")
            assert "matrix.os" in job["runs-on"]
        else:
            assert job["runs-on"] == "ubuntu-24.04"
            assert "qualify.sh dist 3.11 3.12 3.13 3.14" in lines


def test_combined_matrix_and_separate_targeted_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trace dispatch only. Each installed job still runs the actual checks."""
    strategy = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["installed"]["strategy"]
    matrix = strategy["matrix"]
    assert set(matrix) == {"os", "python"}
    architectures = {"ubuntu-24.04": "x86_64", "ubuntu-24.04-arm": "aarch64", "macos-15": "arm64"}
    assert set(matrix["os"]) == architectures.keys()
    assert tuple(matrix["python"]) == ("3.11", "3.12", "3.13", "3.14")
    consumer = RUN["_consumer"]
    globals_ = consumer.__globals__
    wheel = tmp_path / "shepherd_ai-0.4.0-py3-none-any.whl"
    sdist = tmp_path / "shepherd_ai-0.4.0.tar.gz"
    wheel.touch()
    sdist.touch()
    archives = RUN["_archives"](tmp_path)
    records = []

    def launch(command, **kwargs) -> CompletedProcess:
        output = ""
        if "installed_workspace_restore.py" in {Path(arg).name for arg in command}:
            output = json.dumps(_receipt(command[-1]))
        return CompletedProcess(command, 0, stdout=output)

    monkeypatch.setitem(globals_, "_install", lambda root, *a, **kw: root / "env/bin/python")
    monkeypatch.setitem(globals_, "_emit", lambda **data: records.append(data))
    monkeypatch.setitem(globals_, "_target_evidence", lambda *a: [])
    monkeypatch.setattr(globals_["subprocess"], "run", launch)
    for runner in matrix["os"]:
        host = {"architecture": architectures[runner], "os": "Darwin" if runner == "macos-15" else "Linux"}
        for minor in matrix["python"]:
            for archive in archives:
                root = tmp_path / f"{runner}-{minor}-{archive.suffix}"
                root.mkdir()
                consumer(root, archive, minor, host)
    counts = Counter(row["case"] for row in records)
    for case in (
        "consumer-complete",
        "combined-restore",
        "restore-evidence",
        "continuation-copy",
        "continuation-default",
    ):
        assert counts[case] == 24
    for case in ("prepared", "prepared-continuation-copy", "prepared-continuation-default"):
        assert counts[case] == 16
    assert counts["extras"] == 6
    assert counts["volume-unavailable"] == 1
    assert counts["settlement-recovery"] == 2
    for case in ("checkout-controls", "ownership", "history"):
        assert counts[case] == 3
        assert all(row["client"] == "3.12" and row["archive"] == wheel.name for row in records if row["case"] == case)


@pytest.mark.parametrize("fault", ["missing", "duplicate", "wrong-carrier", "empty"])
def test_reject_incomplete_restore(fault: str) -> None:
    """Reject a skipped or repeated edit origin or the wrong backend."""
    receipt = _receipt("copy")
    if fault == "missing":
        del receipt["caller"]
    elif fault == "duplicate":
        receipt["local"] = receipt["caller"]
    elif fault == "wrong-carrier":
        receipt["carrier"] = "ClonefileCarrierBackend"
    else:
        receipt["attempt_id"] = ""
    with pytest.raises((RuntimeError, KeyError)):
        RUN["_restore_result"](json.dumps(receipt), backend="copy")


@pytest.mark.parametrize("case", ["checkout-controls", "ownership", "history", "volume-unavailable"])
def test_reject_empty_targeted_checks(case: str) -> None:
    """A successful process exit alone cannot prove a lifecycle case ran."""
    with pytest.raises((ValueError, RuntimeError)):
        RUN["_target_evidence"](case, "")


def test_reject_unmatched_archives(tmp_path: Path) -> None:
    """A new consumer environment must receive a single matching pair."""
    (tmp_path / "shepherd_ai-0.4.0-py3-none-any.whl").touch()
    (tmp_path / "shepherd_ai-0.3.0.tar.gz").touch()
    with pytest.raises(RuntimeError, match="matching"):
        RUN["_archives"](tmp_path)
