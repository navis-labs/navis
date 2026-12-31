"""Keep verification/baseline.json equal to the tests of this repository.

    uv run python -m verification.baseline                     # after adding tests
    uv run python -m verification.baseline --accept-removals   # after removing or renaming some
    uv run python -m verification.baseline --check

The private CI reference decides which suites exist and which files belong to them. The baseline adds
the test functions of each suite and their number of cases, so that a test cannot disappear without a line
in the diff that a reviewer sees, and an update refuses to drop one unless told to. Nothing is
executed and no database is needed.
"""

import argparse
import json
import re
import sys
from collections import Counter

import pytest

from verification.evidence import BASELINE, ROOT, load_baseline

WORKFLOW = ROOT / "verification/private-ci/ci.yml"


def ci_suites(workflow: str) -> dict[str, list[str]]:
    """The files or directories of every suite that ci.yml runs."""
    quality = re.findall(
        r'uv run pytest (tests/(\w+)) --junitxml="\$RUNNER_TEMP/\2\.xml"', workflow
    )
    groups = re.findall(r"- group: (\S+)\n\s+tests: >-\n((?:\s+tests/\S+\n)+)", workflow)
    suites = [(name, [path]) for path, name in quality]
    suites += [(name, paths.split()) for name, paths in groups]
    if len(dict(suites)) != len(suites) or len(groups) != workflow.count("- group:"):
        raise ValueError("ci.yml has a suite twice, or one that cannot be read")
    return dict(suites)


class Collected:
    def __init__(self) -> None:
        self.names: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.names = [item.nodeid for item in session.items]


def current_tests(suites: dict[str, list[str]]) -> dict[str, dict[str, int]]:
    collected = Collected()
    options = ["--collect-only", "-qqq", "-p", "no:cacheprovider", f"--rootdir={ROOT}"]
    if pytest.main([*options, str(ROOT / "tests")], plugins=[collected]) != 0:
        raise ValueError("pytest cannot collect the tests")
    tests: dict[str, Counter[str]] = {name: Counter() for name in suites}
    for name in collected.names:
        path, _, function = name.partition("[")[0].partition("::")
        owners = [
            suite
            for suite, paths in suites.items()
            if any(path == own or path.startswith(f"{own}/") for own in paths)
        ]
        if len(owners) != 1:
            raise ValueError(f"{path} must belong to exactly one suite in ci.yml")
        # The name that pytest gives to the same test in its JUnit report.
        module = path.removesuffix(".py").replace("/", ".")
        tests[owners[0]][f"{module}.{function.replace('::', '.')}"] += 1
    return {suite: dict(sorted(names.items())) for suite, names in tests.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description="Update or check the baseline of the tests.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only compare")
    mode.add_argument("--accept-removals", action="store_true", help="tests may disappear")
    args = parser.parse_args()
    new = current_tests(ci_suites(WORKFLOW.read_text(encoding="utf-8")))
    old = load_baseline() if BASELINE.exists() else {}
    changed, removed = list(old) != list(new), False
    for suite in sorted({*old, *new}):
        before, after = Counter(old.get(suite, {})), Counter(new.get(suite, {}))
        for sign, names in (("-", before - after), ("+", after - before)):
            for name, number in sorted(names.items()):
                changed, removed = True, removed or sign == "-"
                sys.stdout.write(f"{sign}{number} {suite}: {name}\n")
    if args.check:
        if changed:
            sys.stdout.write("Intended? Run: uv run python -m verification.baseline\n")
        return int(changed)
    if removed and not args.accept_removals:
        sys.stdout.write("Nothing was changed. Tests have disappeared, see the lines with -.\n")
        sys.stdout.write("Intended? Add --accept-removals, and give the reason in the review.\n")
        return 1
    BASELINE.write_text(json.dumps(new, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(f"{sum(sum(names.values()) for names in new.values())} tests\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
