"""Disposable Neon branches, the only place where integration tests may run.

The tests drop schemas and end connections. They therefore run on a branch created for this
run alone, and only after the server itself has confirmed which branch it is.
"""

import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any
from uuid import uuid4

import httpx
import psycopg
from sqlalchemy.engine import make_url

from tests.support.redaction import hide

TEST_DATABASE = "navis_test"
_API = "https://console.neon.tech/api/v2/projects"
_BRANCH_PREFIX = "navis-test-"
# Far longer than any run, so a branch this old was left behind by a run that was killed.
_ABANDONED_AFTER = timedelta(hours=3)
_OPERATION_TIMEOUT_SECONDS = 45
_TLS = {"sslmode": "require", "channel_binding": "require"}
_CI_VARIABLES = ("NEON_TEST_BRANCH_ID", "TEST_DATABASE_URL")

_CONTENTS = """
SELECT (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p', 'm', 'f') AND n.nspname <> 'information_schema'
          AND n.nspname NOT LIKE 'pg\\_%')
     + (SELECT count(*) FROM pg_database
        WHERE NOT datistemplate AND datname NOT IN ('postgres', current_database()))
"""


class UnsafeTestDatabaseError(Exception):
    """The tests cannot prove that the database is disposable. Never contains credentials."""


@dataclass(frozen=True)
class Branch:
    project_id: str
    branch_id: str
    url: str = field(repr=False)  # the direct endpoint

    def __post_init__(self) -> None:
        hide(make_url(self.url).password or "")


@contextmanager
def disposable_branch(
    environ: Mapping[str, str], transport: httpx.BaseTransport | None = None
) -> Generator[Branch]:
    """Use the branch that CI provisioned, or create one and delete it afterwards."""
    project_id = environ.get("NEON_TEST_PROJECT_ID")
    if not project_id:
        raise UnsafeTestDatabaseError("NEON_TEST_PROJECT_ID is not set")
    if any(environ.get(name) for name in _CI_VARIABLES):
        # CI creates and deletes the branch in separate jobs, so that code under test never
        # sees the API key.
        branch_id, url = (environ.get(name, "") for name in _CI_VARIABLES)
        if not branch_id or not url:
            raise UnsafeTestDatabaseError(f"set both or neither: {', '.join(_CI_VARIABLES)}")
        yield Branch(project_id, branch_id, url)
        return
    api_key = environ.get("NEON_API_KEY")
    if not api_key:
        raise UnsafeTestDatabaseError("NEON_API_KEY is not set")
    hide(api_key)
    with httpx.Client(
        base_url=f"{_API}/{project_id}/",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=30,
        transport=transport,
    ) as api:
        _delete_abandoned_branches(api)
        with _created_branch(api, project_id) as branch:
            yield branch


def create_test_database(branch: Branch) -> str:
    """Create the database that the tests may erase, and return its direct URL.

    It fails if the database exists, so two runs can never share a branch.
    """
    verify(branch)
    with psycopg.connect(branch.url, autocommit=True, connect_timeout=30) as connection:
        connection.execute(f"CREATE DATABASE {TEST_DATABASE} TEMPLATE template0")
    return _render(branch.url, database=TEST_DATABASE)


def verify(branch: Branch) -> None:
    """Compare what the server says about itself with what the provisioner created."""
    with psycopg.connect(branch.url, connect_timeout=30) as connection:
        identity = connection.execute(
            "SELECT current_setting('neon.project_id', true), "
            "current_setting('neon.branch_id', true)"
        ).fetchone()
        if identity != (branch.project_id, branch.branch_id):
            raise UnsafeTestDatabaseError("the server is not the provisioned test branch")
        if connection.execute(_CONTENTS).fetchone() != (0,):
            raise UnsafeTestDatabaseError(
                "the branch is not empty: its project must hold no tables and no other databases"
            )


def pooled(url: str) -> str:
    """The same database through Neon's pooler."""
    endpoint, _, domain = (make_url(url).host or "").partition(".")
    return _render(url, host=f"{endpoint}-pooler.{domain}")


@contextmanager
def _created_branch(api: httpx.Client, project_id: str) -> Generator[Branch]:
    created = _request(
        api,
        "POST",
        "branches",
        json={
            "branch": {"name": f"{_BRANCH_PREFIX}{uuid4().hex}"},
            "endpoints": [{"type": "read_write"}],
        },
    )
    branch_id = created["branch"]["id"]
    try:
        for operation in created["operations"]:
            _wait_for(api, operation["id"])
        uris = created.get("connection_uris", [])
        if len(uris) != 1:
            raise UnsafeTestDatabaseError("the test project must have one role and one database")
        yield Branch(project_id, branch_id, _render(uris[0]["connection_uri"], query=_TLS))
    finally:
        _request(api, "DELETE", f"branches/{branch_id}")


def _delete_abandoned_branches(api: httpx.Client) -> None:
    for branch in _request(api, "GET", "branches", params={"search": _BRANCH_PREFIX})["branches"]:
        age = datetime.now(UTC) - datetime.fromisoformat(branch["created_at"])
        is_ours = branch["name"].startswith(_BRANCH_PREFIX) and not branch["default"]
        if is_ours and age > _ABANDONED_AFTER:
            _request(api, "DELETE", f"branches/{branch['id']}")


def _wait_for(api: httpx.Client, operation_id: str) -> None:
    deadline = time.monotonic() + _OPERATION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        status = _request(api, "GET", f"operations/{operation_id}")["operation"]["status"]
        if status in {"finished", "skipped"}:
            return
        if status in {"failed", "error", "cancelled"}:
            break
        time.sleep(0.5)
    raise UnsafeTestDatabaseError("Neon did not finish creating the test branch")


def _request(api: httpx.Client, method: str, path: str, **options: Any) -> dict[str, Any]:
    deadline = time.monotonic() + _OPERATION_TIMEOUT_SECONDS
    while True:
        response = api.request(method, path, **options)
        # Neon locks a project while an earlier operation is still running.
        if response.status_code != HTTPStatus.LOCKED or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    if response.is_error:
        raise UnsafeTestDatabaseError(f"Neon answered {method} with {response.status_code}")
    return response.json() if response.content else {}


def _render(url: str, **changes: Any) -> str:
    return make_url(url).set(**changes).render_as_string(hide_password=False)
