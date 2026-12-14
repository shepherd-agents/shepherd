"""Execute a public release selection and check the resulting JUnit evidence."""

# ruff: noqa: INP001
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.check_executed_evidence import PROFILES, EvidenceProfile, check

ROOT = Path(__file__).resolve().parents[1]
DIALECT = ROOT / "shepherd/packages/dialect"
SELECTIONS = {
    "lane-c": (DIALECT, "tests/test_lane_c_acceptance_gate.py"),
    "native-apply": (DIALECT, "tests/test_workspace_control_apply.py", "-m", "workspace_native_jail"),
    "preparation-linux-policy": (ROOT / "vcs-core/packages/core", "tests/unit/test_preparation_linux.py"),
    "quickstart": (ROOT, "integration-tests/test_quickstart_core.py"),
    "beat0-safety": (
        ROOT,
        "shepherd/packages/dialect/tests/test_handle_return_fence.py",
        "shepherd/packages/dialect/tests/test_placement_refusal_dialect_lane.py",
        "shepherd/packages/dialect/tests/test_model_call_key_shim_dialect.py",
        "shepherd/packages/runtime/tests/unit/step/test_handle_return_fence.py",
        "shepherd/packages/runtime/tests/unit/nucleus/test_placement_refusal.py",
        "shepherd/packages/runtime/tests/unit/nucleus/test_w0_correctness.py",
    ),
}
QUICKSTART = EvidenceProfile(
    name="quickstart",
    required=(
        "integration-tests.test_quickstart_core::test_generated_agent_task_registers_its_exact_source",
        "integration-tests.test_quickstart_core::test_world_channel_quickstart_runs_from_initialized_workspace",
    ),
)


def verify(report: Path, profile: EvidenceProfile) -> None:
    """Require passing results for every selected case, including optional additions."""
    seen: set[str] = set()
    failures = check(
        str(report), required=profile.required, jailed=profile.jailed, forbid_skips=True, exact=profile.exact
    )
    for case in ET.parse(report).iter("testcase"):  # noqa: S314 - JUnit from this local invocation
        case_id = f"{case.get('classname')}::{case.get('name')}"
        if case_id in seen:
            failures.append(f"Duplicate test case {case_id}")
        seen.add(case_id)
        if any(case.find(node) is not None for node in ("skipped", "failure", "error")):
            failures.append(f"Did not pass {case_id}")
    if failures:
        raise SystemExit("\n".join(failures))
    sys.stdout.write(
        f"{profile.name} passed {len(seen)} tests, including all {len(profile.required)} required cases.\n"
    )


def run(name: str) -> None:
    """Run pytest without retries or stale report reuse."""
    cwd, *args = SELECTIONS[name]
    output = ROOT / "tmp/release-evidence"
    output.mkdir(parents=True, exist_ok=True)
    report = Path(tempfile.mkdtemp(dir=output, prefix=f"{name}-")) / "results.xml"
    subprocess.run(
        [sys.executable, "-I", "-m", "pytest", "-q", "-ra", "--strict-markers", f"--junitxml={report}", *args],
        cwd=cwd,
        env={**os.environ, "PREPARATION_REQUIRE_NATIVE": "1"},
        check=True,
    )
    verify(report, QUICKSTART if name == QUICKSTART.name else PROFILES[name])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", choices=sorted(SELECTIONS))
    run(parser.parse_args().selection)
