"""A test cannot disappear without a change of the baseline that a reviewer sees."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from verification import baseline
from verification.baseline import WORKFLOW, ci_suites
from verification.evidence import ROOT, load_baseline


def test_the_baseline_matches_the_tests_of_the_repository() -> None:
    """If this fails after an intended change: uv run python -m verification.baseline"""
    command = [sys.executable, "-m", "verification.baseline", "--check"]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_suites_come_from_ci() -> None:
    workflow = WORKFLOW.read_text()
    suites = ci_suites(workflow)
    assert list(suites) == list(load_baseline())
    assert suites["unit"] == ["tests/unit"]
    assert "tests/integration/test_login.py" in suites["login"]


def test_a_suite_that_cannot_be_read_is_an_error() -> None:
    workflow = WORKFLOW.read_text()
    for broken in (
        workflow.replace("- group: agents", "- group: login"),
        re.sub(r"(- group: agents\n\s+tests:) >-", r"\1 |", workflow),
    ):
        assert broken != workflow
        with pytest.raises(ValueError, match=r"ci\.yml"):
            ci_suites(broken)


def test_an_update_drops_a_test_only_when_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "baseline.json"
    monkeypatch.setattr(baseline, "BASELINE", path)
    monkeypatch.setattr(baseline, "load_baseline", lambda: json.loads(path.read_text()))
    before = {"unit": {"a": 2, "b": 1}, "login": {"c": 1}}
    lost = {"unit": {"a": 2}, "login": {"c": 1}}
    fewer_cases = {"unit": {"a": 1, "b": 1, "new": 1}, "login": {"c": 1}}
    without_suite = {"unit": {"a": 2, "b": 1}}

    def update(tests: dict[str, dict[str, int]], *options: str) -> int:
        def collected(_: object) -> dict[str, dict[str, int]]:
            return tests

        monkeypatch.setattr(baseline, "current_tests", collected)
        monkeypatch.setattr(sys, "argv", ["baseline", *options])
        return baseline.main()

    for after in (lost, fewer_cases, without_suite):
        path.write_text(json.dumps(before))
        assert update(after) == 1
        assert "Nothing was changed" in capsys.readouterr().out
        assert json.loads(path.read_text()) == before
        assert update(after, "--check") == 1
        assert json.loads(path.read_text()) == before
        assert update(after, "--accept-removals") == 0
        assert json.loads(path.read_text()) == after
    # Adding needs no permission.
    path.write_text(json.dumps(lost))
    assert update(before) == 0
    assert json.loads(path.read_text()) == before
