"""Compare what NavisLabs does with what a dataset says that it must do.

    uv run python -m verification.benchmark [DATASET]              # check it, and print its digest
    uv run python -m verification.benchmark DATASET RESULT...      # report what a run has found

A dataset is a world and scenarios. The world is synthetic, or derived from a source that it names.
The steps of a scenario are HTTP requests, so a new layer adds a file to `scenarios` and changes
nothing here. This module never imports the application: what is expected comes from the documented
rules, not from the code under test.
"""

import argparse
import json
import math
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).parents[1]
ORGANIZATIONS = ROOT / "verification/datasets/organizations/v1"
SCHEMA_VERSION = 1
PARTS = {"median": 0.5, "p95": 0.95, "max": 1.0}
NAME = re.compile(r"\{([a-z_][a-z0-9_]*)(\.token)?\}")
OPERATOR = {
    "suspend organization",
    "resume organization",
    "disable human",
    "enable human",
    "disable agent",
    "enable agent",
    # Time cannot be made to pass, so these end what would have ended later.
    "expire invitation",
    "expire human credential",
}


@dataclass(frozen=True)
class Step:
    """A request with its expected answer, a login, or something that an operator does in SQL."""

    kind: str  # "send", "login" or "operator"
    does: str  # "GET /v1/me", who logs in, or what the operator does
    actor: str = "nobody"
    body: dict[str, Any] | None = None
    claims: dict[str, Any] = field(default_factory=dict[str, Any])
    on: str = ""
    save: str | None = None
    status: int = 0
    code: str | None = None
    refused: bool = False  # the documentation says that it is refused, but not with which code
    answer: Any = None  # what the answer must contain
    absent: tuple[str, ...] = ()
    isolated_from: tuple[str, ...] = ()  # organizations that must stay unseen and unchanged

    @property
    def expected(self) -> str:
        if self.refused:
            return "refused"
        return f"{self.status} {self.code}" if self.code else str(self.status)

    @property
    def is_refused(self) -> bool:
        return self.refused or self.status >= 400


@dataclass(frozen=True)
class Scenario:
    id: str
    layer: str
    capability: str
    title: str
    rule: str
    setup: tuple[str, ...]
    steps: tuple[Step, ...]

    @property
    def checks(self) -> list[Step]:
        return [step for step in self.steps if step.kind == "send"]


@dataclass(frozen=True)
class Dataset:
    name: str
    version: str
    digest: str
    world: dict[str, Any]
    scenarios: tuple[Scenario, ...]
    source: str | None = None  # where the relationships come from, if they are not invented


@dataclass(frozen=True)
class Outcome:
    """What happened at one check. `problems` name what differs, and never quote an answer."""

    actual: str
    problems: tuple[str, ...] = ()
    ms: int | None = None  # how long the caller waited


def matches(expected: str, actual: str) -> bool:
    return actual == expected or (expected == "refused" and actual.startswith("4"))


def _read(path: Path) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(path.read_text(encoding="utf-8")))


def digest(root: Path) -> str:
    """Changes with the world or any scenario, so that nobody changes an expectation unseen."""
    whole = sha256()
    for path in [root / "world.json", *sorted((root / "scenarios").glob("*.json"))]:
        content = path.read_bytes()
        whole.update(f"{path.relative_to(root).as_posix()} {len(content)}\n".encode() + content)
    return whole.hexdigest()


def _step(data: dict[str, Any]) -> Step:
    [kind] = {"send", "login", "operator"} & data.keys()
    allowed = {
        "send": {"send", "as", "body", "save", "isolated_from", "expect"},
        "login": {"login", "claims"},
        "operator": {"operator", "on"},
    }[kind]
    expect = data.get("expect", {})
    unknown = (data.keys() - allowed) | (
        expect.keys() - {"status", "code", "refused", "body", "absent"}
    )
    if unknown:
        raise ValueError(f"unknown fields {sorted(unknown)}")
    return Step(
        kind=kind,
        does=data[kind],
        actor=data.get("as", "nobody"),
        body=data.get("body"),
        claims=data.get("claims", {}),
        on=data.get("on", ""),
        save=data.get("save"),
        status=expect.get("status", 0),
        code=expect.get("code"),
        refused=expect.get("refused", False),
        answer=expect.get("body"),
        absent=tuple(expect.get("absent", ())),
        isolated_from=tuple(data.get("isolated_from", ())),
    )


def load(root: Path = ORGANIZATIONS) -> Dataset:
    """Read and check a dataset. Raises ValueError with everything that is wrong."""
    about, world = _read(root / "dataset.json"), _read(root / "world.json")
    scenarios: list[Scenario] = []
    problems: list[str] = []
    for path in sorted((root / "scenarios").glob("*.json")):
        file = _read(path)
        for item in file["scenarios"]:
            try:
                steps = tuple(map(_step, item["steps"]))
            except ValueError as error:
                problems.append(f"{item['id']}: {error}")
                continue
            scenarios.append(
                Scenario(
                    item["id"],
                    file["layer"],
                    file["capability"],
                    item["title"],
                    item["rule"],
                    tuple(item.get("setup", ())),
                    steps,
                )
            )
    found = digest(root)
    source = about.get("source")
    if about.get("synthetic") is not (source is None):
        problems.append("dataset.json must say that the data is synthetic, or name its source")
    if about["digest"] != found:
        problems.append(f"the content has changed: review it, then set digest to {found}")
    problems += _check_world(world)
    ids = [scenario.id for scenario in scenarios]
    problems += [f"{name}: is there twice" for name in sorted({i for i in ids if ids.count(i) > 1})]
    for scenario in scenarios:
        problems += [f"{scenario.id}: {problem}" for problem in _check(scenario, world)]
    if problems:
        raise ValueError("\n".join(problems))
    return Dataset(about["name"], about["version"], found, world, tuple(scenarios), source)


def _check_world(world: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    people = {name for name, who in world["people"].items() if who.get("has_account", True)}
    for name, organization in world["organizations"].items():
        members = organization["members"]
        if "owner" not in members.values():
            problems.append(f"{name}: has no owner")
        if not members.keys() <= people or not {"owner", "admin", "member"} >= {*members.values()}:
            problems.append(f"{name}: has an unknown member or role")
        problems += [
            f"{key}: is registered by {agent['registered_by']}, who may not"
            for key, agent in organization["agents"].items()
            if members.get(agent["registered_by"]) not in {"owner", "admin"}
        ]
    names = [*world["people"], *world["organizations"], *agents_of(world)]
    if len(names) != len(set(names)):
        problems.append("a person, an organization and an agent must not share a name")
    return problems


def agents_of(world: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        key: {**agent, "organization": name}
        for name, organization in world["organizations"].items()
        for key, agent in organization["agents"].items()
    }


def _check(scenario: Scenario, world: dict[str, Any]) -> list[str]:
    """Everything that a step names must exist before it, and every rule must be documented."""
    problems: list[str] = []
    if not scenario.id.startswith(f"{scenario.layer}.{scenario.capability}."):
        problems.append("must start with its layer and capability")
    if not _is_documented(scenario.rule):
        problems.append(f"{scenario.rule} does not exist")
    if not {"agents"} >= set(scenario.setup):
        problems.append("unknown setup")
    if not scenario.checks:
        problems.append("checks nothing")
    agents = set(agents_of(world)) if "agents" in scenario.setup else set[str]()
    accounts = {name for name, who in world["people"].items() if who.get("has_account", True)}
    known = {"nobody", *accounts, *world["organizations"], *agents}
    callers = {"nobody", *accounts, *agents}
    for number, step in enumerate(scenario.steps, 1):
        used = {match[1] for match in NAME.finditer(json.dumps([step.does, step.body, step.on]))}
        expected = {match[1] for match in NAME.finditer(json.dumps([step.answer, step.absent]))}
        saved = {step.save} if step.save else set[str]()
        wrong: list[str] = [f"{name} is not known yet" for name in sorted(used - known)]
        wrong += [f"{name} is not known yet" for name in sorted(expected - known - saved)]
        if step.kind == "login":
            if step.does not in world["people"]:
                wrong.append(f"{step.does} is nobody")
            known.add(step.does)
            callers.add(step.does)
        elif step.kind == "operator":
            if step.does not in OPERATOR or not step.on:
                wrong.append("the operator cannot do this")
        else:
            if step.actor not in callers:
                wrong.append(f"{step.actor} cannot send anything yet")
            if step.refused:
                if step.status or step.code:
                    wrong.append("must expect either any refusal, or a status and code")
            elif not 200 <= step.status < 500 or step.is_refused != (step.code is not None):
                wrong.append("must expect a status, and a code if it is a refusal")
            if step.is_refused and (step.save or step.answer is not None):
                wrong.append("a refusal has nothing to save or to compare")
            if not world["organizations"].keys() >= set(step.isolated_from):
                wrong.append("isolated_from names no organization")
            if saved & known:
                wrong.append(f"{step.save} is known already")
            known |= saved
            callers |= saved
        problems += [f"step {number}: {problem}" for problem in wrong]
    return problems


def _is_documented(rule: str) -> bool:
    name, _, anchor = rule.partition("#")
    path = ROOT / name
    if not name.startswith("docs/") or not path.is_file():
        return False
    headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    # As GitHub makes the anchor of a heading.
    return anchor in {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


def fill(value: Any, names: Mapping[str, str]) -> Any:
    """Put real IDs and tokens in the place of names. Raises KeyError if one is missing."""
    match value:
        case str():
            return NAME.sub(lambda found: names[found[1] + (found[2] or "")], value)
        case list():
            return [fill(item, names) for item in cast("list[Any]", value)]
        case dict():
            items = cast("dict[str, Any]", value).items()
            return {key: fill(item, names) for key, item in items}
        case _:
            return value


def differences(expected: Any, actual: Any, where: str = "body") -> list[str]:
    """Where an answer differs. It may have more fields, but its lists must be complete."""
    match expected, actual:
        case dict(), dict():
            wanted, given = cast("dict[str, Any]", expected), cast("dict[str, Any]", actual)
            return [
                problem
                for key, value in wanted.items()
                for problem in (
                    differences(value, given[key], f"{where}.{key}")
                    if key in given
                    else [f"{where}.{key} is missing"]
                )
            ]
        case list(), list():
            left = list(cast("list[Any]", actual))
            for item in cast("list[Any]", expected):
                same = next((i for i, other in enumerate(left) if not differences(item, other)), -1)
                if same < 0:
                    return [f"{where} lacks an expected entry"]
                del left[same]
            return [f"{where} has {len(left)} more than expected"] if left else []
        case _:
            same_kind = isinstance(expected, bool) == isinstance(actual, bool)
            return [] if expected == actual and same_kind else [f"{where} differs"]


def _measure(scenarios: Iterable[Scenario], outcomes: dict[str, list[Outcome]]) -> dict[str, int]:
    count: dict[str, int] = dict.fromkeys(
        (
            "scenarios",
            "scenarios_as_expected",
            "checks",
            "checks_as_expected",
            "refusals_expected",
            "wrongly_allowed",
            "wrongly_refused",
            "isolation_checks",
            "isolation_as_expected",
        ),
        0,
    )
    for scenario in scenarios:
        checks, found = scenario.checks, outcomes.get(scenario.id, [])
        good = len(found) == len(checks)
        for number, step in enumerate(checks):
            outcome = found[number] if number < len(found) else Outcome("not run", ("not run",))
            status = int(outcome.actual[:3]) if outcome.actual[:3].isdigit() else 0
            good = good and not outcome.problems
            count["checks"] += 1
            count["checks_as_expected"] += not outcome.problems
            count["refusals_expected"] += step.is_refused
            count["wrongly_allowed"] += step.is_refused and 200 <= status < 400
            count["wrongly_refused"] += not step.is_refused and status >= 400
            if step.isolated_from:
                count["isolation_checks"] += 1
                count["isolation_as_expected"] += not outcome.problems
        count["scenarios"] += 1
        count["scenarios_as_expected"] += good
    return count


def _latency(scenarios: Iterable[Scenario], outcomes: dict[str, list[Outcome]]) -> dict[str, int]:
    """In milliseconds, by nearest rank."""
    found = (outcome for scenario in scenarios for outcome in outcomes.get(scenario.id, []))
    waits = sorted(outcome.ms for outcome in found if outcome.ms is not None)
    if not waits:
        return {}
    rank = {name: waits[math.ceil(len(waits) * part) - 1] for name, part in PARTS.items()}
    return {"measured": len(waits), **rank}


def summarize(dataset: Dataset, outcomes: dict[str, list[Outcome]]) -> dict[str, Any]:
    """The evidence of a run. Whatever did not run counts as different from what was expected."""
    groups = sorted({(s.layer, s.capability) for s in dataset.scenarios})
    return {
        "schema_version": SCHEMA_VERSION,
        "dataset": {
            "name": dataset.name,
            "version": dataset.version,
            "digest": dataset.digest,
            "synthetic": dataset.source is None,
        },
        "totals": _measure(dataset.scenarios, outcomes),
        "latency_ms": _latency(dataset.scenarios, outcomes),
        "capabilities": {
            f"{layer}.{capability}": _measure(
                [s for s in dataset.scenarios if (s.layer, s.capability) == (layer, capability)],
                outcomes,
            )
            for layer, capability in groups
        },
        "capability_latency_ms": {
            f"{layer}.{capability}": _latency(
                [s for s in dataset.scenarios if (s.layer, s.capability) == (layer, capability)],
                outcomes,
            )
            for layer, capability in groups
        },
        "scenarios": {
            scenario.id: [
                {"expected": step.expected, "actual": outcome.actual}
                | ({"problems": list(outcome.problems)} if outcome.problems else {})
                | ({} if outcome.ms is None else {"ms": outcome.ms})
                for step, outcome in zip(scenario.checks, outcomes.get(scenario.id, []))  # noqa: B905
            ]
            for scenario in dataset.scenarios
        },
    }


def _outcomes(evidence: object) -> dict[str, list[Outcome]]:
    return {
        name: [
            Outcome(row["actual"], tuple(row.get("problems", ())), row.get("ms")) for row in rows
        ]
        for name, rows in cast("dict[str, Any]", evidence)["scenarios"].items()
    }


def is_consistent(evidence: object, dataset: Dataset) -> bool:
    """Whether evidence is about this dataset, and its numbers follow from its single results."""
    try:
        return summarize(dataset, _outcomes(evidence)) == evidence
    except (AttributeError, KeyError, TypeError):
        return False


def merge(parts: Iterable[object], dataset: Dataset) -> dict[str, Any]:
    """One result from runs of different scenarios. None may count twice."""
    outcomes: dict[str, list[Outcome]] = {}
    for part in parts:
        if not is_consistent(part, dataset):
            raise ValueError("a result is malformed, or of another dataset")
        ran = {name: found for name, found in _outcomes(part).items() if found}
        if twice := outcomes.keys() & ran.keys():
            raise ValueError(f"in two results: {', '.join(sorted(twice))}")
        outcomes |= ran
    return summarize(dataset, outcomes)


def is_as_expected(evidence: object, dataset: Dataset) -> bool:
    if not is_consistent(evidence, dataset):
        return False
    found = cast("dict[str, Any]", evidence)
    rows = [row for scenario in found["scenarios"].values() for row in scenario]
    totals = found["totals"]
    return (
        totals["checks_as_expected"] == totals["checks"] == len(rows) > 0
        and totals["scenarios_as_expected"] == totals["scenarios"]
        and all(matches(row["expected"], row["actual"]) for row in rows)
    )


def describe(evidence: object, dataset: Dataset) -> list[str]:
    """The evidence as Markdown."""
    lines = ["", f"## Benchmark: {dataset.name} {dataset.version}", ""]
    if not is_consistent(evidence, dataset):
        return [*lines, "There is no usable result."]
    found = cast("dict[str, Any]", evidence)
    origin = (
        "Invented organizations"
        if dataset.source is None
        else f"People and organizations from {dataset.source}, with invented roles and operations"
    )
    lines += [
        f"{origin}, checked against the documented rules. This is no measure of "
        "accuracy in production.",
        "",
        "| Capability | Scenarios | Checks as expected | Wrongly allowed | Wrongly refused "
        "| Isolation as expected | Median, 95% (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    waits = found["capability_latency_ms"] | {"**Total**": found["latency_ms"]}
    for name, count in [*found["capabilities"].items(), ("**Total**", found["totals"])]:
        wait = f"{waits[name]['median']}, {waits[name]['p95']}" if waits[name] else "-"
        lines.append(
            f"| {name} | {count['scenarios_as_expected']}/{count['scenarios']} "
            f"| {count['checks_as_expected']}/{count['checks']} "
            f"| {count['wrongly_allowed']}/{count['refusals_expected']} "
            f"| {count['wrongly_refused']}/{count['checks'] - count['refusals_expected']} "
            f"| {count['isolation_as_expected']}/{count['isolation_checks']} "
            f"| {wait} |"
        )
    different: list[str] = []
    for scenario in dataset.scenarios:
        rows = found["scenarios"][scenario.id]
        for number, row in enumerate(rows, 1):
            if "problems" in row:
                actual = re.sub(r"[^\w ]", "?", str(row["actual"]))
                different.append(
                    f"- `{scenario.id}`, check {number}: expected {row['expected']}, got {actual}"
                )
        if len(rows) < len(scenario.checks):
            different.append(f"- `{scenario.id}`: stopped after {len(rows)} checks")
    return [*lines, "", f"Dataset digest `{dataset.digest}`", "", *different[:50]]


def main() -> int:
    parser = argparse.ArgumentParser(description="Check a dataset, or report what runs found.")
    parser.add_argument("dataset", type=Path, nargs="?", default=ORGANIZATIONS)
    parser.add_argument("results", type=Path, nargs="*", help="runs of different scenarios")
    parser.add_argument("--output", type=Path, help="where to write the results as one")
    args = parser.parse_args()
    try:
        dataset = load(args.dataset)
        if args.results:
            evidence = merge([_read(path) for path in args.results], dataset)
            if args.output:
                args.output.write_text(json.dumps(evidence, indent=1) + "\n", encoding="utf-8")
            sys.stdout.write("\n".join(describe(evidence, dataset)).strip() + "\n")
            return 0 if is_as_expected(evidence, dataset) else 1
    except (OSError, ValueError) as error:
        sys.stdout.write(f"{error}\n")
        return 1
    checks = sum(len(scenario.checks) for scenario in dataset.scenarios)
    sys.stdout.write(
        f"{dataset.name} {dataset.version}: {len(dataset.scenarios)} scenarios, {checks} checks, "
        f"digest {dataset.digest}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
