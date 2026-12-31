"""Render a private GitHub Actions dashboard for one run, including its earlier attempts.

"Re-run failed jobs" repeats only some jobs. The others keep the evidence of the attempt in which
they ran last, so the newest evidence of every suite counts, whatever it says.
"""

import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import fields
from pathlib import Path
from typing import Any, cast

from verification.benchmark import Dataset, describe, is_as_expected, load
from verification.evidence import (
    BENCHMARK_SUITE,
    SCHEMA_VERSION,
    Counts,
    is_clean,
    load_baseline,
    provenance,
)

STATUSES = {"passed", "failed", "skipped", "cancelled", "incomplete"}
READ_ERRORS = (OSError, ValueError)
MAX_BYTES = 256 * 1024
# <artifact>/<suite>.json, with the job, the integration group and the attempt in the artifact name.
EVIDENCE = re.compile(
    r"verification-(?:(?P<quality>quality)|integration-(?P<group>[a-z][a-z0-9-]*))"
    r"-(?P<attempt>[1-9][0-9]*)/(?P<suite>[a-z][a-z0-9-]*)\.json"
)

Provenance = dict[str, str | None]
Found = dict[str, dict[int, list[tuple[Path, str]]]]


def find_evidence(root: Path, suites: set[str]) -> tuple[Found, list[str]]:
    """Every evidence file by suite and attempt, and the names of files that should not exist."""
    found: Found = defaultdict(lambda: defaultdict(list))
    unexpected: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        name = path.relative_to(root).as_posix()
        match = EVIDENCE.fullmatch(name)
        if (
            match is None
            or match["suite"] not in suites
            or match["group"] not in (None, match["suite"])
        ):
            unexpected.append(re.sub(r"[^\w./-]", "?", name))
            continue
        job = match["quality"] or "integration"
        found[match["suite"]][int(match["attempt"])].append((path, job))
    return found, unexpected


def load_evidence(
    path: Path, suite: str, tests: int, expected: Provenance
) -> tuple[str, Counts | None]:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return "malformed", None
        data: object = json.loads(raw)
    except READ_ERRORS:
        return "malformed", None
    if not isinstance(data, dict):
        return "malformed", None
    report = cast("dict[str, object]", data)
    if report.get("schema_version") != SCHEMA_VERSION or report.get("suite") != suite:
        return "malformed", None
    if any(key not in report or report[key] != value for key, value in expected.items()):
        return "other revision", None
    status = report.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        return "malformed", None
    payload = report.get("counts")
    if payload is None:
        return ("malformed" if status == "passed" else status), None
    if not isinstance(payload, dict):
        return "malformed", None
    values = cast("dict[str, object]", payload)
    numbers = [values.get(field.name) for field in fields(Counts)]
    checked = [n for n in numbers if isinstance(n, int) and not isinstance(n, bool) and n >= 0]
    if len(checked) != len(numbers) or len(values) != len(numbers):
        return "malformed", None
    counts = Counts(*checked)
    if status == "passed" and (not is_clean(counts) or counts.tests != tests):
        return "malformed", None
    return status, counts


def read_benchmark(attempts: dict[int, list[tuple[Path, str]]]) -> object:
    """What the newest evidence says about the benchmark, whether it can be used or not."""
    if not attempts:
        return None
    try:
        report: Any = json.loads(attempts[max(attempts)][0][0].read_bytes()[: MAX_BYTES + 1])
        return report["benchmark"]
    except (*READ_ERRORS, KeyError, TypeError):
        return None


def judge(
    attempts: dict[int, list[tuple[Path, str]]],
    suite: str,
    tests: int,
    current: Provenance,
    results: dict[str, str],
) -> tuple[str, int | None, Counts | None]:
    """The state of one suite, from its newest evidence only."""
    if not attempts:
        return "missing", None, None
    attempt = max(attempts)
    if len(attempts[attempt]) > 1:
        return "duplicate", attempt, None
    if attempt > int(current["run_attempt"] or 0):
        return "other revision", attempt, None
    [(path, job)] = attempts[attempt]
    status, counts = load_evidence(path, suite, tests, {**current, "run_attempt": str(attempt)})
    # Its job may have run again and stopped before it could write evidence. If GitHub says that
    # the job succeeded, it did not: a job succeeds only after it has uploaded its evidence.
    reused = attempt != int(current["run_attempt"] or 0)
    if status == "passed" and reused and results.get(job) != "success":
        return "unconfirmed", attempt, None
    return status, attempt, counts


def render(
    root: Path,
    current: Provenance,
    results: dict[str, str],
    baseline: dict[str, dict[str, int]],
    dataset: Dataset | None = None,
) -> tuple[str, bool]:
    lines = [
        "# NavisLabs verification dashboard",
        "",
        f"- Source commit: `{current['head_sha']}`",
        f"- Base commit: `{current['base_sha'] or 'not a pull request'}`",
        f"- Tested checkout: `{current['tested_sha']}`",
        f"- Run {current['run_id']}, attempt {current['run_attempt']}, "
        f"evidence schema {SCHEMA_VERSION}",
        "",
        "| Suite | Result | Attempt | Tests | Failed tests | Failures | Errors | Skipped "
        "| Missing | Unexpected | Duration (s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    found, unexpected = find_evidence(root, set(baseline))
    complete = (
        bool(baseline)
        and not unexpected
        and {"quality", "integration"} <= set(results)
        and set(results.values()) == {"success"}
    )
    total = measured = 0
    benchmark: list[str] = []
    for suite, functions in baseline.items():
        status, attempt, counts = judge(
            found[suite], suite, sum(functions.values()), current, results
        )
        if suite == BENCHMARK_SUITE and dataset is not None:
            result = read_benchmark(found[suite])
            benchmark = describe(result, dataset)
            if status == "passed" and not is_as_expected(result, dataset):
                status = "malformed"
        elif suite == BENCHMARK_SUITE:
            status = "malformed"
        complete = complete and status == "passed"
        numbers = " | ".join("-" * 8)
        if counts is not None:
            total += counts.tests
            measured += 1
            numbers = (
                f"{counts.tests} | {counts.failed_tests} | {counts.failures} | {counts.errors} | "
                f"{counts.skipped} | {counts.missing} | {counts.unexpected} | "
                f"{counts.duration_ms / 1000:.2f}"
            )
        lines.append(f"| {suite} | {status} | {attempt or '-'} | {numbers} |")
    lines.extend(["", f"**Overall: {'PASSED' if complete else 'NOT VERIFIED'}**", ""])
    lines.extend(f"Unexpected evidence: `{name}`" for name in unexpected)
    expected = sum(sum(functions.values()) for functions in baseline.values())
    lines.extend(
        [
            f"Unique tests that ran: {total} of {expected} in the baseline, "
            f"across {measured}/{len(baseline)} suites.",
            "Failures and errors are events: one test can cause more than one.",
            "The required CI gate also includes lint, types, packaging and security.",
            "Missing or stale evidence is not a pass. CI results are not production uptime.",
            *benchmark,
        ]
    )
    return "\n".join(lines) + "\n", complete


def main() -> int:
    needs = json.loads(os.environ["NEEDS"])
    results = {job: need["result"] for job, need in needs.items()}
    report, complete = render(Path(sys.argv[1]), provenance(), results, load_baseline(), load())
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as target:
        target.write(report)
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
