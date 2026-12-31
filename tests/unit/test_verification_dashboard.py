"""Only the newest, matching and successful evidence of every suite makes the dashboard green."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from verification.baseline import WORKFLOW, ci_suites
from verification.benchmark import Outcome, load, summarize
from verification.dashboard import EVIDENCE, render
from verification.evidence import ROOT, load_baseline, provenance

BASELINE = {"unit": {"a": 2, "b": 1}, "login": {"c": 3}, "agents": {"d": 3}}
CURRENT = {
    "head_sha": "head",
    "base_sha": "base",
    "tested_sha": "merge",
    "run_id": "123",
    "run_attempt": "1",
}
GREEN = {"quality": "success", "integration": "success", "packaging": "success"}


def file_of(root: Path, suite: str, attempt: int) -> Path:
    job = "quality" if suite in ("unit", "architecture") else f"integration-{suite}"
    return root / f"verification-{job}-{attempt}" / f"{suite}.json"


def evidence(
    root: Path,
    suite: str,
    /,
    attempt: int = 1,
    status: str = "passed",
    tests: int = 3,
    **changes: object,
) -> Path:
    counts = dict.fromkeys(
        ("failed_tests", "failures", "errors", "skipped", "missing", "unexpected"), 0
    )
    if status == "failed":
        counts |= {"failed_tests": 1, "failures": 1}
    document = {
        "schema_version": 2,
        "suite": suite,
        **CURRENT,
        "run_attempt": str(attempt),
        "status": status,
        "counts": {"tests": tests, **counts, "duration_ms": 100},
        **changes,
    }
    path = file_of(root, suite, attempt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def show(root: Path, attempt: int = 1, results: dict[str, str] = GREEN) -> tuple[str, bool]:
    return render(root, {**CURRENT, "run_attempt": str(attempt)}, results, BASELINE)


@pytest.fixture
def complete(tmp_path: Path) -> Path:
    for suite in BASELINE:
        evidence(tmp_path, suite)
    return tmp_path


def test_every_suite_and_every_job_must_succeed(complete: Path) -> None:
    summary, passed = show(complete)
    assert passed
    assert "Unique tests that ran: 9 of 9 in the baseline, across 3/3 suites." in summary
    for line in ("Source commit: `head`", "Base commit: `base`", "Tested checkout: `merge`"):
        assert line in summary
    for job in GREEN:
        assert not show(complete, results={**GREEN, job: "failure"})[1]
        assert not show(complete, results={**GREEN, job: "skipped"})[1]
    assert not show(complete, results={"packaging": "success"})[1]
    assert not show(complete / "nothing")[1]


def test_only_the_repeated_suite_needs_new_evidence(complete: Path) -> None:
    evidence(complete, "login", 1, "failed")
    assert not show(complete)[1]
    evidence(complete, "login", 2)
    summary, passed = show(complete, attempt=2)
    assert passed
    assert "| unit | passed | 1 |" in summary
    assert "| login | passed | 2 |" in summary


def test_an_older_pass_never_hides_a_newer_failure(complete: Path) -> None:
    for status in ("failed", "skipped", "cancelled", "incomplete"):
        evidence(complete, "login", 2, status)
        summary, passed = show(complete, attempt=2)
        assert not passed
        assert f"| login | {status} | 2 |" in summary
        # Still the newest evidence of this suite when something else is repeated.
        assert not show(complete, attempt=3)[1]


def test_an_older_pass_is_not_shown_while_its_job_has_no_success(complete: Path) -> None:
    """The job may have run again and stopped before it could write evidence."""
    for result in ("failure", "cancelled", "skipped"):
        summary, passed = show(complete, 2, {**GREEN, "integration": result})
        assert not passed
        assert "| login | unconfirmed | 1 |" in summary
        assert "| unit | passed | 1 |" in summary


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ({"tested_sha": "other"}, "other revision"),
        ({"head_sha": "other"}, "other revision"),
        ({"base_sha": None}, "other revision"),
        ({"run_id": "122"}, "other revision"),
        ({"run_attempt": "2"}, "other revision"),
        ({"schema_version": 1}, "malformed"),
        ({"suite": "agents"}, "malformed"),
        ({"status": "great"}, "malformed"),
        ({"counts": None}, "malformed"),
        ({"counts": {"tests": 3}}, "malformed"),
        ({"tests": 2}, "malformed"),  # fewer than in the baseline
        ({"tests": -3}, "malformed"),
        ({"tests": True}, "malformed"),
        ({"tests": 0}, "malformed"),
    ],
)
def test_evidence_that_does_not_fit_is_no_pass(
    complete: Path, change: dict[str, object], state: str
) -> None:
    evidence(complete, "login", **change)  # pyright: ignore[reportArgumentType]
    summary, passed = show(complete)
    assert not passed
    assert f"| login | {state} | 1 |" in summary


def test_missing_unreadable_and_duplicate_evidence_is_no_pass(complete: Path) -> None:
    path = file_of(complete, "login", 1)
    for content in ("{broken", "[]", " " * 20000):
        path.write_text(content)
        assert "| login | malformed | 1 |" in show(complete)[0]
        assert not show(complete)[1]
    path.unlink()
    summary, passed = show(complete)
    assert not passed
    assert "| login | missing | - |" in summary
    evidence(complete, "login")
    assert show(complete)[1]
    again = complete / "verification-quality-1" / "login.json"
    again.write_text(path.read_text())
    assert "| login | duplicate | 1 |" in show(complete)[0]
    assert not show(complete)[1]


@pytest.mark.parametrize(
    "name",
    [
        "verification-integration-invented-1/invented.json",
        "verification-integration-agents-1/login.json",
        "verification-integration-login-0/login.json",
        "verification-integration-login-1/extra.txt",
        "login.json",
    ],
)
def test_evidence_that_nobody_expects_is_no_pass(complete: Path, name: str) -> None:
    path = complete / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}")
    summary, passed = show(complete)
    assert not passed
    assert f"Unexpected evidence: `{name}`" in summary


def test_evidence_of_a_later_attempt_is_no_pass(complete: Path) -> None:
    evidence(complete, "login", 3)
    assert not show(complete, attempt=2)[1]


def test_the_command_accepts_a_partly_repeated_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "event.json").write_text("{}")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("NEEDS", json.dumps({job: {"result": r} for job, r in GREEN.items()}))
    baseline, current = load_baseline(), provenance()
    root = tmp_path / "evidence"
    for suite, functions in baseline.items():
        attempt = 2 if suite == "platform" else 1
        tests = sum(functions.values())
        evidence(root, suite, attempt, tests=tests, **{**current, "run_attempt": str(attempt)})  # pyright: ignore[reportArgumentType]

    dataset = load()
    good = {s.id: [Outcome(step.expected) for step in s.checks] for s in dataset.scenarios}
    suite = {**current, "run_attempt": "1", "benchmark": summarize(dataset, good)}
    tests = sum(baseline["benchmark"].values())

    def run() -> int:
        command = [sys.executable, "verification/dashboard.py", str(root)]
        environment = {**os.environ, "PYTHONPATH": "."}
        return subprocess.run(command, cwd=ROOT, env=environment, capture_output=True).returncode

    assert run() == 1  # the suite passed, but there is no result of the comparison
    assert "There is no usable result." in (tmp_path / "summary.md").read_text()
    evidence(root, "benchmark", 1, tests=tests, **suite)  # pyright: ignore[reportArgumentType]
    assert run() == 0
    summary = (tmp_path / "summary.md").read_text()
    checks = sum(map(len, good.values()))
    assert f"| **Total** | {len(good)}/{len(good)} | {checks}/{checks} |" in summary
    assert "**Overall: PASSED**" in summary
    assert "| platform | passed | 2 |" in summary
    file_of(root, "login", 1).unlink()
    assert run() == 1
    assert "| login | missing | - |" in (tmp_path / "summary.md").read_text()


def test_the_workflows_write_what_the_dashboard_reads() -> None:
    quality = WORKFLOW.read_text()
    integration = WORKFLOW.with_name("integration.yml").read_text()
    suites = ci_suites(quality)
    unit = [suite for suite, paths in suites.items() if paths == [f"tests/{suite}"]]
    assert re.findall(r"--suite (\S+)", quality) == unit
    for suite in suites:
        workflow = quality if suite in unit else integration
        [artifact] = re.findall(r"name: (verification-\S.*)", workflow)
        artifact = artifact.replace("${{ inputs.group }}", suite)
        artifact = artifact.replace("${{ github.run_attempt }}", "12")
        match = EVIDENCE.fullmatch(f"{artifact}/{suite}.json")
        assert match is not None
        assert match["attempt"] == "12"
        assert match["group"] == (None if suite in unit else suite)
    # What earlier attempts have uploaded is found only with these.
    download = quality.partition("actions/download-artifact@")[2]
    for line in ("github-token: ${{ github.token }}", "run-id: ${{ github.run_id }}"):
        assert line in download
    assert "actions: read" in quality.partition("\n  required:\n")[2]
