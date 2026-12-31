"""Collect numeric pytest evidence; never retain test output or credentials.

The runner's own Python runs this, without the packages of the project.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

Outcome = Literal["success", "failure", "cancelled", "skipped"]
SCHEMA_VERSION = 2
ROOT = Path(__file__).parents[1]
# The expected suites, and how many cases each test function of a suite has. See baseline.py.
BASELINE = Path(__file__).with_name("baseline.json")
# This suite compares the application with a dataset, and says what it found in a file of its own.
BENCHMARK_SUITE = "benchmark"
MAX_XML_BYTES = 32 * 1024 * 1024
REPORT_ERRORS = (OSError, ValueError, KeyError, ET.ParseError)


@dataclass(frozen=True)
class Counts:
    tests: int  # unique test cases that ran; one case can cause several of the events below
    failed_tests: int
    failures: int  # events: an assertion or an exception in the test itself
    errors: int  # events: a fixture, or a file that cannot be imported
    skipped: int
    missing: int  # in the baseline, but not in the report
    unexpected: int  # in the report, but not in the baseline
    duration_ms: int


def load_baseline(path: Path = BASELINE) -> dict[str, dict[str, int]]:
    baseline: dict[str, dict[str, int]] = json.loads(path.read_text(encoding="utf-8"))
    return baseline


def read_report(path: Path, expected: dict[str, int]) -> tuple[Counts, list[str]]:
    """Count test cases, and name the test functions that differ from the baseline."""
    with path.open("rb") as source:
        raw = source.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise ValueError("unsupported JUnit report")
    document = raw.decode("utf-8")
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("unsupported JUnit report")
    # This is pytest's own bounded, local report. DTDs and entities are refused above.
    root = ET.fromstring(document)  # noqa: S314
    if root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("expected one pytest suite")
    suite = root[0]
    duration = float(suite.attrib["time"])
    if not math.isfinite(duration) or not 0 <= duration <= 86400:
        raise ValueError("invalid duration")

    # A test that fails and whose fixture then fails too is reported as two cases of one name.
    seen: set[tuple[str, str]] = set()
    failed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    events = Counter[str]()
    for case in suite.iter("testcase"):
        key = (case.attrib["classname"], case.attrib["name"])
        found = Counter(child.tag for child in case)
        for kind in ("failure", "error", "skipped"):
            events[kind] += found[kind]
        if not key[0]:
            continue  # a file that could not be imported, or was skipped as a whole
        seen.add(key)
        if found["failure"] or found["error"]:
            failed.add(key)
        if found["skipped"]:
            skipped.add(key)
    # After an interruption the list has more than the total: a test without a result.
    totals = [int(suite.attrib[key]) for key in ("tests", "failures", "errors", "skipped")]
    reported = [len(list(suite.iter("testcase"))), *(events[k] for k in ("failure", "error"))]
    if totals != [*reported, events["skipped"]]:
        raise ValueError("the report contradicts itself")

    ran = Counter(f"{module}.{name.partition('[')[0]}" for module, name in seen)
    missing, unexpected = Counter(expected) - ran, ran - Counter(expected)
    changes = [f"missing: {name} ({n})" for name, n in sorted(missing.items())]
    changes += [f"not in the baseline: {name} ({n})" for name, n in sorted(unexpected.items())]
    counts = Counts(
        tests=len(seen - skipped),
        failed_tests=len(failed),
        failures=events["failure"],
        errors=events["error"],
        skipped=events["skipped"],
        missing=missing.total(),
        unexpected=unexpected.total(),
        duration_ms=round(duration * 1000),
    )
    return counts, changes


def is_clean(counts: Counts) -> bool:
    problems = (
        counts.failed_tests,
        counts.failures,
        counts.errors,
        counts.skipped,
        counts.missing,
        counts.unexpected,
    )
    return counts.tests > 0 and not any(problems)


def collect(
    path: Path, outcome: Outcome, expected: dict[str, int]
) -> tuple[dict[str, object], list[str]]:
    """An absent, empty or inconsistent report must never be evidence of success."""
    if outcome in ("skipped", "cancelled"):
        return {"status": outcome, "counts": None}, []
    try:
        counts, changes = read_report(path, expected)
    except REPORT_ERRORS:
        status = "failed" if outcome == "failure" else "incomplete"
        return {"status": status, "counts": None}, []
    passed = outcome == "success" and is_clean(counts)
    return {"status": "passed" if passed else "failed", "counts": asdict(counts)}, changes


def add_benchmark(result: dict[str, object], path: Path | None) -> None:
    """Without a readable result of the comparison, the suite has not passed."""
    try:
        if path is None:
            raise ValueError("no result")
        result["benchmark"] = json.loads(path.read_text(encoding="utf-8"))
    except REPORT_ERRORS:
        result["benchmark"] = None
        if result["status"] == "passed":
            result["status"] = "incomplete"


def git(root: Path, *arguments: str) -> str:
    command = ["git", "-C", str(root), *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout  # noqa: S603


def provenance(root: Path = ROOT) -> dict[str, str | None]:
    """What was tested, by which run.

    For a pull request GitHub checks out a temporary merge of its last commit into the base branch,
    so neither GITHUB_SHA nor the checkout is a commit of the pull request.
    """
    tested = git(root, "rev-parse", "HEAD").strip()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    head, base = tested, None
    if "pull_request" in event:
        head = event["pull_request"]["head"]["sha"]
        # Read from the commit itself: the base branch can move on after the event. A shallow
        # clone has the names of the parents, but not the parents.
        header = git(root, "cat-file", "-p", "HEAD").partition("\n\n")[0]
        parents = re.findall(r"^parent (\w+)$", header, re.MULTILINE)
        if len(parents) != 2 or parents[1] != head:
            raise ValueError("the checkout is not the merge of this pull request")
        base = parents[0]
    return {
        "head_sha": head,
        "base_sha": base,
        "tested_sha": tested,
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    baseline = load_baseline()
    parser.add_argument("--suite", required=True, choices=list(baseline))
    parser.add_argument(
        "--outcome", required=True, choices=["success", "failure", "cancelled", "skipped"]
    )
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--benchmark", type=Path, help="what the benchmark suite has found")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result, changes = collect(args.junit, args.outcome, baseline[args.suite])
    if args.suite == BENCHMARK_SUITE:
        add_benchmark(result, args.benchmark)
    document = {
        "schema_version": SCHEMA_VERSION,
        "suite": args.suite,
        **provenance(),
        **result,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    # Only the log of the job names tests. The evidence and the summary have numbers.
    sys.stdout.writelines(f"{change}\n" for change in changes)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as target:
            target.write(f"\n### Verification: {args.suite}\n\n")
            target.write(f"Status: **{result['status']}**\n\n")
            target.write(f"```json\n{json.dumps(result['counts'], indent=2)}\n```\n")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
