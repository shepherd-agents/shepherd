"""Public evidence must come from a fresh, successful invocation."""

# ruff: noqa: INP001
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import public_evidence as evidence
from scripts.check_executed_evidence import EvidenceProfile

CASE = '<testcase classname="tests" name="required"/>'
PROFILE = EvidenceProfile(name="proof", required=("tests::required",))


@pytest.mark.parametrize(
    "cases",
    [
        "",
        CASE * 2,
        '<testcase classname="tests" name="required"><skipped/></testcase>',
        CASE + '<testcase classname="tests" name="additional"><skipped/></testcase>',
        CASE + '<testcase classname="tests" name="additional"><error/></testcase>',
    ],
)
def test_incomplete_or_ambiguous_report_is_rejected(tmp_path: Path, cases: str) -> None:
    """A passing case cannot hide missing, duplicate, skipped, or errored legs."""
    report = tmp_path / "report.xml"
    report.write_text(f"<testsuite>{cases}</testsuite>")
    with pytest.raises(SystemExit):
        evidence.verify(report, PROFILE)


def test_failed_pytest_cannot_reuse_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Even valid XML from the same run cannot mask a nonzero pytest exit."""
    monkeypatch.setattr(evidence, "ROOT", tmp_path)
    monkeypatch.setitem(evidence.SELECTIONS, "proof", (tmp_path, "test_case.py"))
    monkeypatch.setitem(evidence.PROFILES, "proof", PROFILE)
    reports: list[Path] = []

    def fake_pytest(command: list[str], *, check: bool, **kwargs) -> None:
        (report,) = [Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--junitxml=")]
        assert not report.exists()
        reports.append(report)
        report.write_text(f"<testsuite>{CASE}</testsuite>")
        if len(reports) > 1 and check:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", fake_pytest)
    evidence.run("proof")
    with pytest.raises(subprocess.CalledProcessError):
        evidence.run("proof")
    assert len(set(reports)) == 2
