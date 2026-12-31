"""The safeguards around the tests themselves. Neon's API is simulated here."""

import asyncio
import json
import re
import secrets
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.engine import make_url

from tests.support.neon import Branch, UnsafeTestDatabaseError, disposable_branch, pooled
from tests.support.process import Computer
from tests.support.redaction import hide, redact
from verification.baseline import WORKFLOW

API = {"NEON_TEST_PROJECT_ID": "test-project", "NEON_API_KEY": "hunter2"}
ROOT = Path(__file__).resolve().parents[2]
URI = "postgresql://owner:hunter2@ep-a-1.eu-central-1.aws.neon.tech/neondb?sslmode=require"


class FakeNeon(httpx.BaseTransport):
    def __init__(self) -> None:
        self.branches: dict[str, dict[str, object]] = {}
        self.operation = "finished"
        self.uris = [{"connection_uri": URI}]
        self.locked = 0

    def add(self, branch_id: str, name: str, *, hours: int = 0, default: bool = False) -> None:
        created = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        self.branches[branch_id] = {
            "id": branch_id,
            "name": name,
            "default": default,
            "created_at": created,
        }

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer hunter2"
        path = request.url.path.removeprefix("/api/v2/projects/test-project/")
        if self.locked:
            self.locked -= 1
            return httpx.Response(423)
        match request.method, path.split("/"):
            case "GET", ["branches"]:
                return httpx.Response(200, json={"branches": list(self.branches.values())})
            case "GET", ["operations", _]:
                return httpx.Response(200, json={"operation": {"status": self.operation}})
            case "POST", ["branches"]:
                self.add("br-new", json.loads(request.read())["branch"]["name"])
                created = {"branch": self.branches["br-new"], "operations": [{"id": "op-1"}]}
                return httpx.Response(201, json=created | {"connection_uris": self.uris})
            case "DELETE", ["branches", branch_id]:
                del self.branches[branch_id]
                return httpx.Response(200, json={})
            case _:
                return httpx.Response(404)


def test_a_run_gets_its_own_branch_and_deletes_it_even_after_a_failure() -> None:
    neon = FakeNeon()
    neon.locked = 1

    def run() -> None:
        with disposable_branch(API, neon) as branch:
            assert (branch.project_id, branch.branch_id) == ("test-project", "br-new")
            options = {"sslmode": "require", "channel_binding": "require"}
            assert make_url(branch.url).query == options
            assert "hunter2" not in repr(branch)
            assert list(neon.branches) == ["br-new"]
            raise RuntimeError("a test failed")

    with pytest.raises(RuntimeError, match="a test failed"):
        run()
    assert neon.branches == {}


@pytest.mark.parametrize("problem", ["operation failed", "ambiguous database"])
def test_a_branch_that_cannot_be_used_is_deleted(problem: str) -> None:
    neon = FakeNeon()
    if problem == "operation failed":
        neon.operation = "failed"
    else:
        neon.uris = []
    with pytest.raises(UnsafeTestDatabaseError), disposable_branch(API, neon):
        pass
    assert neon.branches == {}


def test_only_abandoned_test_branches_are_cleaned_up() -> None:
    neon = FakeNeon()
    neon.add("br-main", "navis-test-template", hours=99, default=True)
    neon.add("br-abandoned", "navis-test-1", hours=4)
    neon.add("br-running", "navis-test-2", hours=1)
    neon.add("br-other", "my-navis-test-work", hours=99)
    with disposable_branch(API, neon):
        pass
    assert set(neon.branches) == {"br-main", "br-running", "br-other"}


def test_a_branch_provisioned_by_ci_is_used_without_the_api() -> None:
    environ = {
        "NEON_TEST_PROJECT_ID": "test-project",
        "NEON_TEST_BRANCH_ID": "br-ci",
        "TEST_DATABASE_URL": URI,
    }
    with disposable_branch(environ) as branch:
        assert (branch.branch_id, branch.url) == ("br-ci", URI)


@pytest.mark.parametrize(
    ("environ", "reason"),
    [
        ({}, "NEON_TEST_PROJECT_ID is not set"),
        ({"NEON_TEST_PROJECT_ID": "p"}, "NEON_API_KEY is not set"),
        ({"NEON_TEST_PROJECT_ID": "p", "TEST_DATABASE_URL": URI}, "set both or neither"),
        # The application's own database is never a fallback.
        ({"NEON_TEST_PROJECT_ID": "p", "NAVIS_DATABASE_URL": URI}, "NEON_API_KEY is not set"),
    ],
)
def test_incomplete_provisioning_is_refused(environ: dict[str, str], reason: str) -> None:
    with pytest.raises(UnsafeTestDatabaseError, match=reason) as caught, disposable_branch(environ):
        pass
    assert "hunter2" not in str(caught.value)


def test_the_pooled_endpoint_is_derived_from_the_direct_one() -> None:
    url = make_url(pooled(URI))
    assert url.host == "ep-a-1-pooler.eu-central-1.aws.neon.tech"
    assert url == make_url(URI).set(host=url.host)


def run_pytest(test_file: Path, *options: str) -> subprocess.CompletedProcess[str]:
    """Run a file outside the project with the project's configuration and hooks."""
    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-pno:cacheprovider",
            "-ptests.conftest",
            "-c",
            project,
            *options,
            test_file,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_a_test_that_hangs_is_stopped(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    assert 0 < float(request.config.getini("timeout")) <= 60

    test_file = tmp_path / "test_hangs.py"
    test_file.write_text(
        "import asyncio\n\n\nasync def test_hangs() -> None:\n    await asyncio.Event().wait()\n"
    )
    result = run_pytest(test_file, "--timeout=1")
    assert result.returncode == pytest.ExitCode.TESTS_FAILED
    assert "Timeout (>1.0s)" in result.stdout


SLOW_TEST = """
import asyncio
import pytest

@pytest.fixture
async def resource():
    users = set()
    yield users
    print("still in use:", len(users))

async def test_slow(resource):
    resource.add("test")
    try:
        await asyncio.Event().wait()
    finally:
        await asyncio.sleep(0.01)  # such as a rollback
        resource.clear()

async def test_next(resource):
    await asyncio.sleep(0)
"""


def test_a_slow_test_is_cancelled_before_its_fixtures_are_closed(tmp_path: Path) -> None:
    """Otherwise a fixture closes a session while the test is still committing it."""
    test_file = tmp_path / "test_slow.py"
    test_file.write_text(SLOW_TEST)
    result = run_pytest(test_file, "--timeout=1", "-s")
    assert "Timeout (>1.0s), the test was cancelled" in result.stdout
    assert "1 failed, 1 passed" in result.stdout  # and no error of a fixture
    assert result.stdout.count("still in use: 0") == 2


async def test_a_command_ends_with_the_test_that_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[asyncio.subprocess.Process] = []
    start = asyncio.create_subprocess_exec

    async def record(*arguments: Any, **options: Any) -> asyncio.subprocess.Process:
        started.append(await start(*arguments, **options))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await Computer(tmp_path).run("http.server", "0")
    assert [process.returncode for process in started] == [-signal.SIGKILL]


# A password is generated, because the secret scanner in CI would report an invented one.
LEAKS = """
import secrets
from pathlib import Path
import pytest
from sqlalchemy import text
from navis.platform.database import Database
from tests.support.app import UNREACHABLE_DATABASE_URL, make_settings
from tests.support.redaction import hide

GENERATED = secrets.token_urlsafe(32)
URL = UNREACHABLE_DATABASE_URL.replace("unit-test", GENERATED)
Path(__file__).with_name("generated").write_text(GENERATED)
hide(GENERATED)

async def test_driver_error():
    async with Database(make_settings(database_url=URL)).session() as session:
        await session.execute(text("SELECT 1"))

def test_shortened_assertion():
    url = "x" * 60 + URL
    assert url == "another"

def test_captured_output():
    print("connecting to " + URL)
    raise RuntimeError

@pytest.fixture
def broken():
    raise RuntimeError(URL)

def test_fixture_error(broken):
    pass
"""


@pytest.mark.parametrize("options", [[], ["--tb=long", "--showlocals", "-vv"]])
def test_a_hidden_password_is_never_reported(tmp_path: Path, options: list[str]) -> None:
    test_file, junit = tmp_path / "test_leaks.py", tmp_path / "junit.xml"
    test_file.write_text(LEAKS)
    result = run_pytest(test_file, f"--junit-xml={junit}", "-ojunit_logging=all", *options)
    password = (tmp_path / "generated").read_text()
    for report in (result.stdout + result.stderr, junit.read_text()):
        assert "connecting to postgresql://navis:***@127.0.0.1" in report
        assert not [n for n in range(len(password) - 5) if password[n : n + 6] in report]
    assert "3 failed, 1 error" in result.stdout


def test_redaction_masks_whole_values_and_parts_only() -> None:
    password = secrets.token_urlsafe(32)
    hide(password)
    assert redact(f"user:{password}@host\n") == "user:***@host\n"
    assert redact(f"'{password[:9]}...{password[-8:]}'") == "'***...***'"


def test_credentials_are_hidden_as_soon_as_they_are_known() -> None:
    api_key, password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    unavailable = httpx.MockTransport(lambda _: httpx.Response(500))
    with (
        pytest.raises(UnsafeTestDatabaseError),
        disposable_branch({**API, "NEON_API_KEY": api_key}, unavailable),
    ):
        pass
    Branch("project", "branch", URI.replace("hunter2", password))
    assert redact(f"{api_key} {password}") == "*** ***"


def test_ci_runs_every_integration_test_exactly_once() -> None:
    """A file that no group names would never run, and nobody would notice."""
    workflow = WORKFLOW.read_text()
    assigned = re.findall(r"tests/integration/[\w/]+\.py", workflow)
    existing = [
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "tests/integration").rglob("*.py")
        if path.name != "conftest.py"
    ]
    assert sorted(assigned) == sorted(existing)
    assert not re.search(r"--ignore|--deselect|\s-[km]\s|continue-on-error", workflow)


def test_ci_cannot_pass_while_a_job_was_skipped() -> None:
    workflow = WORKFLOW.read_text()
    jobs = re.findall(r"^  (\w+):$", workflow.partition("\njobs:\n")[2], re.MULTILINE)
    required = workflow.partition("\n  required:\n")[2]
    needed = re.search(r"needs: \[(.+)\]", required)
    assert needed is not None
    assert [*needed[1].split(", "), "required"] == jobs
    assert "if: always()" in required
    assert f'"{" ".join(["success"] * (len(jobs) - 1))}"' in required


def test_contributor_checks_do_not_replace_trusted_verification() -> None:
    workflow = WORKFLOW.read_text()
    integration = workflow.partition("\n  integration:\n")[2].partition("\n  packaging:\n")[0]
    contributor = workflow.partition("\n  contributor:\n")[2].partition("\n  # The only check")[0]
    assert "github.event_name != 'pull_request' ||" in integration
    assert "github.event.pull_request.head.repo.full_name == github.repository &&" in integration
    assert "github.event.pull_request.user.login != 'dependabot[bot]'" in integration
    assert "github.actor != 'dependabot[bot]'" in integration
    assert "needs: [quality, packaging, security]" in contributor
    assert "if: always()" in contributor
    assert "permissions: {}" in contributor
    assert 'test "$RESULTS" = "success success success"' in contributor
    assert "secrets." not in contributor
    assert "pull_request_target:" not in workflow
    assert '--log-opts="--all"' in workflow

    # Public contributor workflows never execute the private reference or claim full verification.
    public = (ROOT / ".github/workflows/ci.yml").read_text()
    jobs = re.findall(r"^  (\w+):$", public.partition("\njobs:\n")[2], re.MULTILINE)
    assert jobs == ["quality", "packaging", "security", "contributor"]
    assert "permissions:\n  contents: read" in public
    assert "needs: [quality, packaging, security]" in public
    assert 'test "$RESULTS" = "success success success"' in public
    assert "secrets." not in public
    assert "vars." not in public
    assert "pull_request_target:" not in public
    assert "actions/upload-artifact@" not in public
    assert "Full Neon integration and benchmark verification were not run." in public
