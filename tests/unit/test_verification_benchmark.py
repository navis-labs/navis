"""The benchmark says only what a run has shown, and its dataset asks only for what exists."""

import ast
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from navis.app.factory import create_app
from tests.support.app import make_settings
from verification import benchmark
from verification.benchmark import (
    ORGANIZATIONS,
    Outcome,
    describe,
    differences,
    fill,
    is_as_expected,
    is_consistent,
    load,
    matches,
    merge,
    summarize,
)
from verification.evidence import add_benchmark

DATASET = load()
CHALLENGE = ORGANIZATIONS.parents[1] / "organizations-challenge/v1"
EXTERNAL = ORGANIZATIONS.parents[1] / "amazon-access/v1"


def perfect() -> dict[str, list[Outcome]]:
    return {s.id: [Outcome(step.expected) for step in s.checks] for s in DATASET.scenarios}


@pytest.mark.parametrize(
    ("root", "version", "digest"),
    [
        (
            ORGANIZATIONS,
            "1.0.0",
            "f75b49463b3b32545402200259e163e8d8e769a51219fbae280d61282503bfa9",
        ),
        (CHALLENGE, "1.0.0", "92e371b98df8813354975e29a78246385e94e169d6743998d1fce6a81d21aaff"),
        (EXTERNAL, "1.1.0", "436a820432863eb705e5a4899d6990ee8a3978358fcc7a1df5c5487c6c6d2e05"),
    ],
)
def test_a_published_version_never_changes(root: Path, version: str, digest: str) -> None:
    dataset = load(root)
    assert (dataset.version, dataset.digest) == (version, digest)


@pytest.mark.parametrize("root", [ORGANIZATIONS, CHALLENGE, EXTERNAL])
def test_the_dataset_asks_only_for_operations_that_exist(root: Path) -> None:
    documented = {
        (method.upper(), re.compile(re.sub(r"\{\w+\}", "[^/]+", path)))
        for path, operations in create_app(make_settings()).openapi()["paths"].items()
        for method in operations
    }
    unknown = [
        step.does
        for scenario in load(root).scenarios
        for step in scenario.checks
        if step.expected != "404 not_found"
        and not any(
            step.does.startswith(f"{method} ")
            and path.fullmatch(step.does.split(" ", 1)[1].partition("?")[0])
            for method, path in documented
        )
    ]
    assert unknown == []


def test_what_is_expected_does_not_come_from_the_application() -> None:
    tree = ast.parse(Path(benchmark.__file__).read_text())
    imported = {
        name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in (
            [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else [alias.name for alias in node.names]
        )
    }
    assert not imported & {"navis", "navis_sdk", "navis_cli", "tests"}


@pytest.fixture
def copy(tmp_path: Path) -> Callable[..., Path]:
    def change(file: str, old: str, new: str, *, accepted: bool = True) -> Path:
        root = tmp_path / "dataset"
        shutil.copytree(ORGANIZATIONS, root)
        text = (root / file).read_text()
        assert old in text
        (root / file).write_text(text.replace(old, new, 1))
        if accepted:
            about = json.loads((root / "dataset.json").read_text())
            about["digest"] = benchmark.digest(root)
            (root / "dataset.json").write_text(json.dumps(about))
        return root

    return change


def test_a_changed_expectation_is_noticed(copy: Callable[..., Path]) -> None:
    file = "scenarios/iam-isolation.json"
    root = copy(file, '"status": 403', '"status": 404', accepted=False)
    with pytest.raises(ValueError, match="the content has changed"):
        load(root)


@pytest.mark.parametrize(
    ("file", "old", "new", "problem"),
    [
        ("world.json", '"jonas": "owner", "ingrid": "owner"', '"jonas": "admin"', "has no owner"),
        ("world.json", '"mei": "member"', '"mei": "boss"', "unknown member or role"),
        ("world.json", '"registered_by": "tomas"', '"registered_by": "mei"', "who may not"),
        ("scenarios/iam-agents.json", '"as": "tomas"', '"as": "stranger"', "cannot send"),
        ("scenarios/iam-agents.json", '"as": "tomas"', '"by": "tomas"', "unknown fields"),
        ("scenarios/iam-agents.json", "{triage}", "{nothing}", "nothing is not known yet"),
        ("scenarios/iam-agents.json", "#agents", "#robots", "does not exist"),
        ("scenarios/iam-agents.json", '"id": "iam.agents.', '"id": "iam.x.', "must start with"),
        ("scenarios/iam-isolation.json", ', "code": "organization_access_denied"', "", "a code"),
        ("scenarios/iam-isolation.json", '["northwind"]', '["nowhere"]', "no organization"),
        ("scenarios/iam-lifecycle.json", '"suspend organ', '"delete organ', "operator cannot"),
        ("dataset.json", '"synthetic": true', '"synthetic": false', "is synthetic"),
    ],
)
def test_a_dataset_that_makes_no_sense_is_refused(
    copy: Callable[..., Path], file: str, old: str, new: str, problem: str
) -> None:
    with pytest.raises(ValueError, match=problem):
        load(copy(file, old, new))


@pytest.mark.parametrize(
    ("expected", "actual", "count"),
    [
        ({"a": 1}, {"a": 1, "b": 2}, 0),
        ({"a": 1}, {"a": 2}, 1),
        ({"a": None}, {}, 1),
        ({"a": True}, {"a": 1}, 1),
        ({"items": [{"id": 1}, {"id": 2}]}, {"items": [{"id": 2, "x": 0}, {"id": 1}]}, 0),
        ({"items": [{"id": 1}]}, {"items": [{"id": 1}, {"id": 2}]}, 1),
        ({"items": [{"id": 1}, {"id": 1}]}, {"items": [{"id": 1}, {"id": 2}]}, 1),
        ({"items": []}, {"items": None}, 1),
    ],
)
def test_answers_are_compared_completely(expected: Any, actual: Any, count: int) -> None:
    assert len(differences(expected, actual)) == count


def test_a_refusal_without_a_documented_code_accepts_any_refusal() -> None:
    assert matches("refused", "403 permission_denied")
    assert matches("refused", "404 member_not_found")
    assert not matches("refused", "200")
    assert not matches("refused", "500 internal_server_error")
    assert not matches("refused", "not run")
    assert not matches("403 permission_denied", "404 member_not_found")


def test_names_become_ids_and_tokens() -> None:
    names = {"mei": "1", "laptop.token": "secret"}
    assert fill({"a": ["{mei}/x", 3, None], "b": "{laptop.token}"}, names) == {
        "a": ["1/x", 3, None],
        "b": "secret",
    }
    with pytest.raises(KeyError):
        fill("{laptop}", names)


def test_a_complete_run_without_a_problem_is_as_expected() -> None:
    evidence = json.loads(json.dumps(summarize(DATASET, perfect())))
    assert is_as_expected(evidence, DATASET)
    totals = evidence["totals"]
    assert totals["checks"] == sum(len(scenario.checks) for scenario in DATASET.scenarios)
    assert (totals["wrongly_allowed"], totals["wrongly_refused"]) == (0, 0)
    assert "no measure of accuracy in production" in "\n".join(describe(evidence, DATASET))


def test_each_kind_of_difference_is_counted() -> None:
    outcomes = perfect()
    outcomes["iam.isolation.agent-stays-home"][1] = Outcome("200", ("the status differs",))
    outcomes["iam.agents.issuer-demoted"][1] = Outcome("401 invalid_credential", ("differs",))
    outcomes["iam.lifecycle.departure"].pop()  # it stopped early
    del outcomes["platform.service.healthy"]  # it did not run
    evidence = summarize(DATASET, outcomes)
    before = summarize(DATASET, perfect())["totals"]
    changes = {key: value - before[key] for key, value in evidence["totals"].items()}
    assert {key: value for key, value in changes.items() if value} == {
        "scenarios_as_expected": -4,
        "checks_as_expected": -5,
        "wrongly_allowed": 1,
        "wrongly_refused": 1,
        "isolation_as_expected": -1,
    }
    assert is_consistent(evidence, DATASET)
    assert not is_as_expected(evidence, DATASET)
    text = "\n".join(describe(evidence, DATASET))
    assert "`iam.isolation.agent-stays-home`, check 2: expected 403" in text
    assert "`platform.service.healthy`: stopped after 0 checks" in text


def test_evidence_that_was_improved_by_hand_is_refused() -> None:
    outcomes = perfect()
    outcomes["iam.isolation.agent-stays-home"][1] = Outcome("200", ("the status differs",))
    honest = summarize(DATASET, outcomes)
    good = summarize(DATASET, perfect())
    row = honest["scenarios"]["iam.isolation.agent-stays-home"][1]
    without_problem: dict[str, Any] = honest["scenarios"] | {
        "iam.isolation.agent-stays-home": [
            *good["scenarios"]["iam.isolation.agent-stays-home"][:1],
            {key: value for key, value in row.items() if key != "problems"},
            *good["scenarios"]["iam.isolation.agent-stays-home"][2:],
        ]
    }
    forgeries: list[Any] = [
        honest | {"totals": good["totals"]},
        good | {"scenarios": honest["scenarios"]},
        good | {"scenarios": without_problem},
        good | {"dataset": good["dataset"] | {"digest": "0" * 64}},
        good | {"scenarios": {}},
        {},
        None,
    ]
    for forged in forgeries:
        assert not is_as_expected(forged, DATASET)


def test_the_parts_of_a_run_become_one_result() -> None:
    outcomes = {
        name: [Outcome(found.actual, ms=number) for number, found in enumerate(rows, 1)]
        for name, rows in perfect().items()
    }
    names = sorted(outcomes)
    parts = [
        summarize(DATASET, {name: outcomes[name] for name in some})
        for some in (names[:9], names[9:])
    ]
    assert not any(is_as_expected(part, DATASET) for part in parts)
    merged = merge(parts, DATASET)
    assert merged == summarize(DATASET, outcomes)
    assert is_as_expected(merged, DATASET)
    waits = sorted(found.ms for rows in outcomes.values() for found in rows if found.ms)
    assert merged["latency_ms"] == {
        "measured": len(waits),
        "median": waits[(len(waits) - 1) // 2],
        "p95": waits[-(-len(waits) * 95 // 100) - 1],
        "max": waits[-1],
    }
    with pytest.raises(ValueError, match="in two results"):
        merge([parts[0], parts[0]], DATASET)
    with pytest.raises(ValueError, match="another dataset"):
        merge(parts, load(CHALLENGE))


def test_the_suite_has_not_passed_without_a_result(tmp_path: Path) -> None:
    path = tmp_path / "benchmark.json"
    for missing in (None, path):
        result: dict[str, object] = {"status": "passed"}
        add_benchmark(result, missing)
        assert result == {"status": "incomplete", "benchmark": None}
    path.write_text('{"totals": {}}')
    result = {"status": "failed"}
    add_benchmark(result, path)
    assert result == {"status": "failed", "benchmark": {"totals": {}}}
