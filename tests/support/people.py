"""People who log in and work together, and what they expect of each other's organizations."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_urlsafe
from types import MappingProxyType
from typing import Any, LiteralString, cast
from uuid import UUID, uuid7

import httpx
import psycopg
import pytest
from sqlalchemy import CursorResult, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.oidc import FakeProvider, another_browser, log_in

NAMES = {
    "priya": "Priya Raman",
    "tomas": "Tomás Oliveira",
    "mei": "Mei Tanaka",
    "jonas": "Jonas Lindqvist",
    "nadia": "Nadia Haddad",
}


@dataclass(frozen=True)
class Person:
    """A human who is logged in, with a browser of their own."""

    id: UUID
    browser: httpx.AsyncClient

    async def call(self, method: str, path: str = "", **body: Any) -> tuple[int, Any]:
        url = f"/v1/organizations{path}"
        response = await self.browser.request(method, url, json=body or None)
        return response.status_code, response.json() if response.content else None

    async def accept(self, token: str) -> tuple[int, Any]:
        response = await self.browser.post("/v1/invitations/accept", json={"token": token})
        return response.status_code, response.json()

    async def create(self, name: str, kind: str = "shared") -> str:
        status, created = await self.call("POST", kind=kind, name=name)
        assert status == 201
        return created["id"]

    async def names(self) -> list[str]:
        status, page = await self.call("GET")
        assert status == 200
        return [item["name"] for item in page["items"]]


class Meet:
    """Log someone in, in a new browser. `claims` replace what the provider says about them.

    Several people can do so at once.
    """

    def __init__(
        self,
        first: httpx.AsyncClient,
        provider: FakeProvider,
        owner: psycopg.Connection,
        browsers: AsyncExitStack,
    ) -> None:
        self._first, self._provider, self._owner = first, provider, owner
        self._browsers = browsers

    async def __call__(self, who: str, **claims: Any) -> Person:
        browser = await self._open_browser()
        says = {
            "sub": who,
            "name": NAMES[who],
            "email": f"{who}@example.com",
            "email_verified": True,
        } | claims
        await log_in(browser, self._provider, says)
        return Person(UUID((await browser.get("/v1/me")).json()["id"]), browser)

    async def again(self, *who: str) -> list[Person]:
        """People who are logged in already, for tests that are not about logging in.

        Stores what a login does, in one round trip instead of about 30 for each person.
        """
        people: list[Person] = []
        with self._owner.pipeline(), self._owner.cursor() as cursor:
            for name in who:
                person, token = Person(uuid7(), await self._open_browser()), token_urlsafe(32)
                host = str(person.browser.base_url.host)
                # As cookies of a host without a dot are kept.
                domain = host if "." in host else f"{host}.local"
                person.browser.cookies.set("navis_session", token, domain=domain)
                cursor.execute(
                    "INSERT INTO principals (id, kind, status) VALUES (%s, 'human', 'active')",
                    [person.id],
                )
                cursor.execute(
                    "INSERT INTO human_identities (principal_id, kind, display_name) "
                    "VALUES (%s, 'human', %s)",
                    [person.id, NAMES[name]],
                )
                cursor.execute(
                    "INSERT INTO external_identities (issuer, subject, principal_id) "
                    "VALUES (%s, %s, %s)",
                    [self._provider.issuer, name, person.id],
                )
                cursor.execute(
                    "INSERT INTO browser_sessions (digest, principal_id, principal_epoch, "
                    "expires_at, absolute_expires_at, verified_email_digest) "
                    "VALUES (%s, %s, 0, now() + interval '8 hours', now() + interval '7 days', %s)",
                    [_sha256(token), person.id, _sha256(f"{name}@example.com")],
                )
                people.append(person)
        return people

    async def _open_browser(self) -> httpx.AsyncClient:
        browser = await self._browsers.enter_async_context(another_browser(self._first))
        browser.headers["Origin"] = "http://127.0.0.1:8000"
        return browser


@asynccontextmanager
async def meeting(
    first: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> AsyncGenerator[Meet]:
    """Everyone uses the server that `first` does."""
    async with AsyncExitStack() as browsers:
        yield Meet(first, provider, owner, browsers)


def found(owner: psycopg.Connection, person: Person, name: str) -> str:
    """What `person.create` does, in one round trip."""
    organization_id = uuid7()
    with owner.pipeline(), owner.cursor() as cursor:
        cursor.execute(
            "INSERT INTO organizations (id, kind, name) VALUES (%s, 'shared', %s)",
            [organization_id, name],
        )
        cursor.execute(
            "INSERT INTO memberships (organization_id, principal_id, role, status) "
            "VALUES (%s, %s, 'owner', 'active')",
            [organization_id, person.id],
        )
        cursor.execute(
            "INSERT INTO security_events "
            "(organization_id, actor_id, action, request_id, operator_login, changes) "
            "VALUES (%s, %s, 'organization.created', %s, NULL, '{}')",
            [organization_id, person.id, uuid7()],
        )
    return str(organization_id)


def join(owner: psycopg.Connection, organization_id: str, person: Person, role: str) -> None:
    """What accepting an invitation does."""
    owner.execute(
        "INSERT INTO memberships (organization_id, principal_id, role, status) "
        "VALUES (%s, %s, %s, 'active')",
        [organization_id, person.id, role],
    )


@dataclass(frozen=True)
class Northwind:
    """A company with one person in each role, and Jonas from another company."""

    id: str
    priya: Person  # owner
    tomas: Person  # admin
    mei: Person  # member
    jonas: Person  # owner of Contoso only
    contoso: str


def rows(owner: psycopg.Connection, query: LiteralString) -> list[tuple[Any, ...]]:
    return owner.execute(query).fetchall()


def split_token(token: str) -> tuple[str, str]:
    """What a token starts with, and its secret, which can contain "_" itself."""
    navis, kind, identifier, secret = token.split("_", 3)
    return f"{navis}_{kind}_{identifier}", secret


def problem(status: int, code: str) -> Any:
    class Problem:
        def __eq__(self, other: object) -> bool:
            match other:
                case (int() as found, {"code": str() as found_code}):
                    return (found, found_code) == (status, code)
                case _:
                    return False

        def __hash__(self) -> int:
            return hash((status, code))

        def __repr__(self) -> str:
            return f"problem({status}, {code!r})"

    return Problem()


DENIED = problem(403, "organization_access_denied")
FORBIDDEN = problem(403, "permission_denied")
INVALID = problem(401, "invalid_credential")
NO_LOGIN = problem(401, "authentication_required")
UNKNOWN_CREDENTIAL = problem(404, "credential_not_found")
LIMIT = problem(409, "credential_limit_reached")
EXCEEDED = problem(409, "scope_exceeded")
UNKNOWN_MEMBER = problem(404, "member_not_found")


async def attempt(
    session: AsyncSession,
    organization_id: UUID,
    actor: UUID,
    *statements: str,
    token: str | None = None,
    human_token: str | None = None,
    others: Mapping[str, UUID] = MappingProxyType({}),
) -> int:
    """Run SQL as the application's login, in a context that the application would refuse.

    Return how many rows the last statement found or changed.
    """
    affected = 0
    given = {"organization": organization_id, "actor": actor, **others}
    async with session.begin():
        await session.execute(
            text(
                "SELECT set_config('navis.organization_id', :organization, true), "
                "set_config('navis.principal_id', :actor, true), "
                "set_config('navis.credential', :credential, true), "
                "set_config('navis.human_credential', :human_credential, true)"
            ),
            {
                "organization": str(organization_id),
                "actor": str(actor),
                "credential": _digest(token),
                "human_credential": _digest(human_token),
            },
        )
        for statement in statements:
            names = {name for name in given if f":{name}" in statement}
            result = await session.execute(text(statement), {name: given[name] for name in names})
            found = cast("CursorResult[Any]", result)
            affected = len(found.all()) if found.returns_rows else found.rowcount
    return affected


def _digest(token: str | None) -> str:
    return "" if token is None else _sha256(token).hex()


def _sha256(secret: str) -> bytes:
    return sha256(secret.encode()).digest()


async def refused(write: Awaitable[object]) -> None:
    with pytest.raises(DBAPIError) as refusal:
        await write
    assert isinstance(refusal.value.orig, psycopg.errors.InsufficientPrivilege)


async def send(
    via: Person, credential: Any, path: str = "/agents/me", method: str = "GET", **body: Any
) -> tuple[int, Any]:
    """A request with only this credential. It shares nothing with `via` but the server."""
    async with another_browser(via.browser) as client:
        headers = {"Authorization": f"Bearer {credential['token']}"}
        response = await client.request(method, f"/v1{path}", json=body or None, headers=headers)
        return response.status_code, response.json() if response.content else None


async def until_waiting(observer: psycopg.Connection, count: int) -> None:
    for _ in range(200):
        if observer.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone() == (
            count,
        ):
            return
        await asyncio.sleep(0.1)
    pytest.fail(f"expected {count} transactions to wait for a lock")
