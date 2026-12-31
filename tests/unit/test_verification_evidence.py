"""The evidence collector exposes only numbers and cannot invent success."""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from verification.evidence import ROOT, collect, git, load_baseline, provenance

EXPECTED = {"tests.unit.test_x.test_a": 2, "tests.unit.test_x.TestB.test_c": 1}
CASES = [
    ("tests.unit.test_x", "test_a[1]", ""),
    ("tests.unit.test_x", "test_a[2]", ""),
    ("tests.unit.test_x.TestB", "test_c", ""),
]


def report(path: Path, cases: list[tuple[str, str, str]] = CASES, **totals: int) -> Path:
    body = ""
    for module, name, event in cases:
        content = f"<{event}>private-output</{event}>" if event else ""
        body += f'<testcase classname="{module}" name="{name}">{content}</testcase>'
    counts = {
        "tests": len(cases),
        "failures": sum(event == "failure" for *_, event in cases),
        "errors": sum(event == "error" for *_, event in cases),
        "skipped": sum(event == "skipped" for *_, event in cases),
        **totals,
    }
    attributes = " ".join(f'{key}="{value}"' for key, value in counts.items())
    path.write_text(
        f'<testsuites><testsuite {attributes} time="1.25">{body}</testsuite></testsuites>',
        encoding="utf-8",
    )
    return path


def with_event(index: int, event: str) -> list[tuple[str, str, str]]:
    return [(m, n, event if i == index else "") for i, (m, n, _) in enumerate(CASES)]


def run_pytest(directory: Path, source: str) -> tuple[Path, int]:
    """What pytest really reports, instead of what we think that it reports."""
    (directory / "pytest.ini").write_text("[pytest]\n")
    (directory / "test_real.py").write_text(source)
    junit = directory / "real.xml"
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--junitxml={junit}"]
    return junit, subprocess.run([*command, "."], cwd=directory, capture_output=True).returncode


def test_success_contains_only_numbers(tmp_path: Path) -> None:
    result, changes = collect(report(tmp_path / "result.xml"), "success", EXPECTED)
    assert result == {
        "status": "passed",
        "counts": {
            "tests": 3,
            "failed_tests": 0,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "missing": 0,
            "unexpected": 0,
            "duration_ms": 1250,
        },
    }
    assert not changes
    failed, _ = collect(report(tmp_path / "x.xml", with_event(0, "failure")), "failure", EXPECTED)
    assert "private" not in json.dumps(failed)
    assert "test_" not in json.dumps(failed)


def test_failed_or_skipped_tests_never_pass(tmp_path: Path) -> None:
    path = tmp_path / "result.xml"
    for event in ("failure", "error", "skipped"):
        assert collect(report(path, with_event(1, event)), "success", EXPECTED)[0]["status"] == (
            "failed"
        )
    assert collect(report(path), "failure", EXPECTED)[0]["status"] == "failed"
    assert collect(path, "skipped", EXPECTED)[0] == {"status": "skipped", "counts": None}
    assert collect(path, "cancelled", EXPECTED)[0] == {"status": "cancelled", "counts": None}


def test_missing_empty_or_invalid_evidence_never_passes(tmp_path: Path) -> None:
    path = tmp_path / "result.xml"
    assert collect(path, "success", EXPECTED)[0] == {"status": "incomplete", "counts": None}
    assert collect(report(path, []), "success", {})[0]["status"] == "failed"
    for text in ("<broken", '<!DOCTYPE root [<!ENTITY private "example">]><root/>'):
        path.write_text(text, encoding="utf-8")
        assert collect(path, "success", EXPECTED)[0]["status"] == "incomplete"
    assert collect(path, "failure", EXPECTED)[0] == {"status": "failed", "counts": None}
    # The totals say something else than the cases.
    for total in ("tests", "failures", "errors", "skipped"):
        report(path, CASES, **{total: 1})
        assert collect(path, "success", EXPECTED)[0]["status"] == "incomplete"


def test_a_test_that_fails_twice_is_counted_once(tmp_path: Path) -> None:
    junit, code = run_pytest(
        tmp_path,
        "import pytest\n"
        "@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError\n"
        "def test_both(broken): assert False\n"
        "def test_cleanup_only(broken): pass\n"
        "def test_good(): pass\n",
    )
    assert code == 1
    assert 'tests="4"' in junit.read_text()  # pytest itself counts the first test twice
    expected = {f"test_real.{name}": 1 for name in ("test_both", "test_cleanup_only", "test_good")}
    result, changes = collect(junit, "failure", expected)
    assert result["status"] == "failed"
    counts = result["counts"]
    assert isinstance(counts, dict)
    del counts["duration_ms"]
    assert counts == {
        "tests": 3,
        "failed_tests": 2,
        "failures": 1,
        "errors": 2,
        "skipped": 0,
        "missing": 0,
        "unexpected": 0,
    }
    assert not changes


def test_an_interrupted_test_does_not_count_as_passed(tmp_path: Path) -> None:
    junit, code = run_pytest(
        tmp_path,
        "import pytest\n"
        "def test_good(): pass\n"
        "def test_stopped(): pytest.exit('stop', returncode=0)\n",
    )
    assert code == 0
    # One test according to the total, a second one without a name or a result in the list.
    assert 'tests="1"' in junit.read_text()
    assert junit.read_text().count("<testcase") == 2
    expected = {"test_real.test_good": 1, "test_real.test_stopped": 1}
    assert collect(junit, "success", expected)[0]["status"] == "incomplete"


@pytest.mark.parametrize(
    ("cases", "missing", "unexpected", "named"),
    [
        (CASES[1:], 1, 0, "missing: tests.unit.test_x.test_a (1)"),
        (CASES[:2], 1, 0, "missing: tests.unit.test_x.TestB.test_c (1)"),
        ([*CASES, ("tests.unit.test_x", "test_new", "")], 0, 1, "test_x.test_new (1)"),
        # The total stays the same, but one test has disappeared.
        ([*CASES[:2], ("tests.unit.test_x", "test_new", "")], 1, 1, "TestB.test_c (1)"),
    ],
)
def test_changed_tests_need_a_changed_baseline(
    tmp_path: Path, cases: list[tuple[str, str, str]], missing: int, unexpected: int, named: str
) -> None:
    result, changes = collect(report(tmp_path / "result.xml", cases), "success", EXPECTED)
    assert result["status"] == "failed"
    counts = result["counts"]
    assert isinstance(counts, dict)
    assert (counts["missing"], counts["unexpected"]) == (missing, unexpected)
    assert named in "\n".join(changes)


def commit(root: Path, message: str) -> str:
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    git(root, *identity, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", message)
    return git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[object], None]:
    path = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_SHA", "not-used")

    def write(payload: object) -> None:
        path.write_text(json.dumps(payload))

    return write


def test_a_pull_request_names_its_own_commit_and_the_tested_merge(
    tmp_path: Path, event: Callable[[object], None]
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "base")
    commit(origin, "start")
    git(origin, "switch", "-qc", "feature")
    head = commit(origin, "feature")
    git(origin, "switch", "-q", "base")
    base = commit(origin, "the base branch has moved on")
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    git(origin, *identity, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "feature")
    merge = git(origin, "rev-parse", "HEAD").strip()
    # As actions/checkout does it: without the parents.
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--depth=1", origin.as_uri(), str(checkout))

    event({"pull_request": {"head": {"sha": head}, "base": {"sha": "older"}}})
    found = provenance(checkout)
    assert found == {
        "head_sha": head,
        "base_sha": base,
        "tested_sha": merge,
        "run_id": "123",
        "run_attempt": "2",
    }
    assert len({head, base, merge}) == 3

    event({"pull_request": {"head": {"sha": base}}})
    with pytest.raises(ValueError, match="not the merge of this pull request"):
        provenance(checkout)

    event({"ref": "refs/heads/development"})
    pushed = provenance(checkout)
    assert (pushed["head_sha"], pushed["base_sha"], pushed["tested_sha"]) == (merge, None, merge)


def test_the_command_writes_evidence_and_fails_when_a_test_is_lost(
    tmp_path: Path, event: Callable[[object], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    event({})
    summary, output = tmp_path / "summary.md", tmp_path / "out" / "architecture.json"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    cases = [
        (*name.rsplit(".", 1), "")
        for name, number in load_baseline()["architecture"].items()
        for _ in range(number)
    ]
    cases = [(module, f"{name}[{i}]", event) for i, (module, name, event) in enumerate(cases)]

    def run(suite: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "verification/evidence.py", "--suite", suite]
        command += ["--outcome", "success", "--junit", str(tmp_path / "junit.xml")]
        command += ["--output", str(output)]
        return subprocess.run(command, cwd=ROOT, capture_output=True, text=True)

    report(tmp_path / "junit.xml", cases)
    assert run("architecture").returncode == 0
    document = json.loads(output.read_text())
    assert document["status"] == "passed"
    assert document["schema_version"] == 2
    assert document["tested_sha"] == git(ROOT, "rev-parse", "HEAD").strip()
    assert "Status: **passed**" in summary.read_text()

    report(tmp_path / "junit.xml", cases[1:])
    lost = run("architecture")
    assert lost.returncode == 1
    assert lost.stdout.startswith("missing: tests.architecture.")
    assert json.loads(output.read_text())["counts"]["missing"] == 1
    assert "tests.architecture" not in output.read_text() + summary.read_text()

    assert run("invented").returncode == 2
