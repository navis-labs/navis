"""Login, sessions and logout: real HTTP to a signing provider, and the real schema."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable
from datetime import timedelta
from hashlib import sha256
from typing import Any, LiteralString
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.app.factory import create_app
from navis.iam.api import (
    AccountDisabledError,
    AuthenticationRequiredError,
    OrganizationAccessDeniedError,
    OrganizationId,
    PrincipalId,
    authorize,
)
from navis.iam.oidc import HumanClaims
from navis.iam.sessions import SessionLifetime, authenticate, close_session, open_session
from navis.iam.transactions import credential_transaction, identify, login_transaction
from navis.platform.config import Settings
from navis.platform.database import Database
from tests.support.app import LogReader, running
from tests.support.oidc import FakeProvider, another_browser, log_in, start

LIFETIME = SessionLifetime(idle=timedelta(hours=1), absolute=timedelta(days=1))
OLIVIA = HumanClaims("https://login.example.com", "olivia", "Olivia")
BEN = HumanClaims("https://login.example.com", "ben", "Ben")
IDENTITY_TABLES = ("principals", "human_identities", "external_identities")
TABLES = (*IDENTITY_TABLES, "login_attempts", "browser_sessions")
ACME = OrganizationId(UUID(int=1))
OWN_PAGE = {"Origin": "http://127.0.0.1:8000"}
SESSION_COOKIE = "navis_session"


@pytest.fixture
def owner(migrated: psycopg.Connection) -> psycopg.Connection:
    """Sees and changes every row, unlike the application."""
    return migrated


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    database: Database,
) -> AsyncGenerator[AsyncSession]:
    async with database.session() as session:
        yield session


@pytest.fixture
async def browser(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    login_settings: Settings,
) -> AsyncGenerator[httpx.AsyncClient]:
    async with running(create_app(login_settings)) as client:
        yield client


def counts(owner: psycopg.Connection, *tables: LiteralString) -> list[int]:
    found: list[int] = []
    for table in tables:
        row = owner.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608
        assert row is not None
        found.append(row[0])
    return found


def problem(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


# The whole flow, as a browser sees it


async def test_login_profile_and_logout(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection, logs: LogReader
) -> None:
    response = await log_in(browser, provider)
    assert response.status_code == 302
    assert response.headers["Location"] == "http://localhost:3000/home"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    (cookie,) = [
        value
        for value in response.headers.get_list("Set-Cookie")
        if value.startswith(SESSION_COOKIE)
    ]
    assert cookie.endswith("; HttpOnly; Max-Age=604800; Path=/; SameSite=lax")
    assert "navis_login" not in browser.cookies
    token = browser.cookies[SESSION_COOKIE]

    profile = await browser.get("/v1/me")
    (principal_id,) = owner.execute("SELECT id FROM principals").fetchone() or (None,)
    assert profile.json() == {
        "id": str(principal_id),
        "display_name": "Olivia Owner",
        "credential": None,
    }
    assert profile.headers["Cache-Control"] == "no-store"
    assert counts(owner, *TABLES) == [1, 1, 1, 0, 1]
    stored = owner.execute("SELECT digest FROM browser_sessions").fetchone()
    assert stored == (sha256(token.encode()).digest(),)

    assert (await browser.post("/v1/auth/logout", headers=OWN_PAGE)).status_code == 204
    assert SESSION_COOKIE not in browser.cookies
    reused = await browser.get("/v1/me", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
    assert problem(reused) == (401, "authentication_required")

    output = str(logs())
    assert not [secret for secret in (*provider.issued, token) if secret in output]


async def test_a_human_is_recognized_by_subject_and_not_by_email(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    async def identity(**claims: Any) -> str:
        provider.claims = claims
        assert (await log_in(browser, provider)).status_code == 302
        return (await browser.get("/v1/me")).json()["id"]

    first = await identity(sub="user-1", email="shared@example.com")
    assert await identity(sub="user-1", email="new@example.com", name="New Name") == first
    assert await identity(sub="user-2", email="shared@example.com") != first
    assert counts(owner, *IDENTITY_TABLES) == [2, 2, 2]


async def test_a_callback_works_once(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    answer = await start(browser, provider)
    login_cookie = {"Cookie": f"navis_login={browser.cookies['navis_login']}"}
    responses = [
        await browser.get("/v1/auth/callback", params=answer, headers=login_cookie)
        for _ in range(2)
    ]
    assert responses[0].status_code == 302
    assert problem(responses[1]) == (400, "invalid_login")
    assert provider.requests.count("token") == 1
    assert counts(owner, "browser_sessions") == [1]


async def test_simultaneous_callbacks_create_one_session(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    answer = await start(browser, provider)
    calls = [browser.get("/v1/auth/callback", params=answer) for _ in range(5)]
    statuses = sorted(response.status_code for response in await asyncio.gather(*calls))
    assert statuses == [302, 400, 400, 400, 400]
    assert counts(owner, "browser_sessions") == [1]


@pytest.mark.parametrize("failure", ["denied", "bad token"])
async def test_a_failed_login_leaves_nothing_and_cannot_be_retried(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection, failure: str
) -> None:
    answer = await start(browser, provider)
    first = answer
    if failure == "denied":
        first = {"state": answer["state"], "error": "access_denied"}
    else:
        provider.claims = {"nonce": "another-login"}
    assert problem(await browser.get("/v1/auth/callback", params=first)) == (400, "invalid_login")
    provider.claims = {}
    again = await browser.get("/v1/auth/callback", params=answer)
    assert problem(again) == (400, "invalid_login")
    assert counts(owner, *TABLES) == [0, 0, 0, 0, 0]


async def test_a_login_can_be_finished_only_by_the_browser_that_started_it(
    browser: httpx.AsyncClient, provider: FakeProvider
) -> None:
    answer = await start(browser, provider)
    async with another_browser(browser) as other:
        refused = await other.get("/v1/auth/callback", params=answer)
        assert problem(refused) == (400, "invalid_login")
        await start(other, provider)
        refused = await other.get("/v1/auth/callback", params=answer)
        assert problem(refused) == (400, "invalid_login")
    assert provider.requests.count("token") == 0
    assert (await browser.get("/v1/auth/callback", params=answer)).status_code == 302


async def test_an_unknown_state_or_an_expired_attempt_is_refused(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    answer = await start(browser, provider)
    unknown = await browser.get("/v1/auth/callback", params=answer | {"state": "x"})
    assert problem(unknown) == (400, "invalid_login")
    owner.execute("UPDATE login_attempts SET expires_at = now()")
    expired = await browser.get("/v1/auth/callback", params=answer)
    assert problem(expired) == (400, "invalid_login")
    assert provider.requests.count("token") == 0


async def test_a_planted_session_is_not_adopted_and_the_previous_one_ends(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    browser.cookies.set(SESSION_COOKIE, "planted-by-an-attacker", domain="test.local", path="/")
    await log_in(browser, provider)
    async with another_browser(browser) as attacker:
        planted = {"Cookie": f"{SESSION_COOKIE}=planted-by-an-attacker"}
        assert (await attacker.get("/v1/me", headers=planted)).status_code == 401
    before = owner.execute("SELECT digest FROM browser_sessions").fetchall()
    await log_in(browser, provider)
    after = owner.execute("SELECT digest FROM browser_sessions").fetchall()
    assert len(before) == len(after) == 1
    assert before != after


async def test_another_site_cannot_log_a_human_out(
    browser: httpx.AsyncClient, provider: FakeProvider
) -> None:
    await log_in(browser, provider)
    for headers in ({}, {"Origin": "https://attacker.example"}):
        refused = await browser.post("/v1/auth/logout", headers=headers)
        assert problem(refused) == (403, "untrusted_origin")
    assert (await browser.get("/v1/me")).status_code == 200


async def test_disabling_a_human_ends_every_session_for_good(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    await log_in(browser, provider)
    assert (await browser.get("/v1/me")).status_code == 200
    owner.execute("UPDATE principals SET status = 'disabled'")
    assert problem(await browser.get("/v1/me")) == (401, "authentication_required")
    assert problem(await log_in(browser, provider)) == (403, "account_disabled")

    owner.execute("UPDATE principals SET status = 'active'")
    assert problem(await browser.get("/v1/me")) == (401, "authentication_required")
    await log_in(browser, provider)
    assert (await browser.get("/v1/me")).status_code == 200


async def test_no_connection_is_held_while_the_provider_answers(
    login_settings: Settings,
    provider: FakeProvider,
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
) -> None:
    """The pool has one connection, so the provider could not use it if the login held it."""
    app = create_app(
        login_settings.model_copy(
            update={"database_pool_size": 1, "database_pool_timeout_seconds": 5}
        )
    )

    async def query() -> None:
        async with app.state.database.session() as session, session.begin():
            await session.execute(text("SELECT 1"))

    provider.while_answering = query
    async with running(app) as browser:
        assert (await log_in(browser, provider)).status_code == 302


# Identities


async def test_simultaneous_first_logins_create_one_human(
    database: Database, owner: psycopg.Connection
) -> None:
    async def first_login() -> PrincipalId:
        async with database.session() as session:
            token = await open_session(session, OLIVIA, LIFETIME)
            return (await authenticate(session, token, LIFETIME)).principal_id

    principals = await asyncio.gather(*(first_login() for _ in range(5)))
    assert len(set(principals)) == 1
    assert counts(owner, *IDENTITY_TABLES, "browser_sessions") == [1, 1, 1, 5]


async def test_a_login_that_fails_halfway_creates_nobody(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    impossible = SessionLifetime(idle=timedelta(days=2), absolute=timedelta(days=1))
    with pytest.raises(IntegrityError):
        await open_session(session, OLIVIA, impossible)
    assert counts(owner, *TABLES) == [0, 0, 0, 0, 0]
    await open_session(session, OLIVIA, LIFETIME)


async def test_the_same_subject_at_another_issuer_is_another_human(session: AsyncSession) -> None:
    principals = {
        (
            await authenticate(session, await open_session(session, claims, LIFETIME), LIFETIME)
        ).principal_id
        for claims in (OLIVIA, HumanClaims("https://other.example.com", "olivia", "Olivia"))
    }
    assert len(principals) == 2


def test_the_database_refuses_a_second_human_or_a_second_login(owner: psycopg.Connection) -> None:
    ids = [uuid4(), uuid4()]
    insert = "INSERT INTO external_identities (issuer, subject, principal_id) VALUES (%s, %s, %s)"
    for principal_id in ids:
        owner.execute("INSERT INTO principals VALUES (%s, 'human', 'active')", [principal_id])
        owner.execute("INSERT INTO human_identities VALUES (%s, 'human', 'x')", [principal_id])
    owner.execute(insert, ["issuer", "subject", ids[0]])
    for subject, principal_id in (("subject", ids[1]), ("another", ids[0])):
        with pytest.raises(psycopg.errors.UniqueViolation):
            owner.execute(insert, ["issuer", subject, principal_id])


async def test_a_new_human_can_enter_no_organization(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    owner.execute("INSERT INTO organizations (id, kind, name) VALUES (%s, 'shared', 'x')", [ACME])
    human = await authenticate(session, await open_session(session, OLIVIA, LIFETIME), LIFETIME)
    with pytest.raises(OrganizationAccessDeniedError):
        await authorize(session, human.principal_id, ACME)


# Sessions


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE browser_sessions SET expires_at = now()",
        "UPDATE browser_sessions SET expires_at = now(), absolute_expires_at = now()",
        "DELETE FROM browser_sessions",
        "UPDATE principals SET status = 'disabled'",
        "UPDATE principals SET status = 'disabled'; UPDATE principals SET status = 'active'",
    ],
)
async def test_an_ended_session_is_refused(
    session: AsyncSession, owner: psycopg.Connection, change: LiteralString
) -> None:
    token = await open_session(session, OLIVIA, LIFETIME)
    await authenticate(session, token, LIFETIME)
    owner.execute(change)
    with pytest.raises(AuthenticationRequiredError):
        await authenticate(session, token, LIFETIME)


async def test_a_used_session_is_renewed_but_never_past_its_absolute_end(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    def remaining() -> timedelta:
        row = owner.execute("SELECT expires_at - now() FROM browser_sessions").fetchone()
        assert row is not None
        return row[0]

    def version() -> Any:
        return owner.execute("SELECT xmin::text, expires_at FROM browser_sessions").fetchone()

    token = await open_session(session, OLIVIA, LIFETIME)
    fresh = version()
    await authenticate(session, token, LIFETIME)
    assert version() == fresh  # reading soon again writes nothing

    owner.execute("UPDATE browser_sessions SET expires_at = now() + interval '10 minutes'")
    await authenticate(session, token, LIFETIME)
    assert timedelta(minutes=55) < remaining() <= timedelta(hours=1)

    owner.execute(
        "UPDATE browser_sessions SET expires_at = now() + interval '10 minutes', "
        "absolute_expires_at = now() + interval '20 minutes'"
    )
    await authenticate(session, token, LIFETIME)
    assert timedelta(minutes=15) < remaining() <= timedelta(minutes=20)


async def test_a_login_that_overlaps_a_disabling_gives_no_lasting_session(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    """It checked the status before the account was disabled, and saves its session afterwards."""
    await open_session(session, OLIVIA, LIFETIME)

    def disable(_connection: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if statement.startswith("INSERT INTO browser_sessions"):
            owner.execute("UPDATE principals SET status = 'disabled'")

    event.listen(Engine, "before_cursor_execute", disable)
    try:
        token = await open_session(session, OLIVIA, LIFETIME)
    finally:
        event.remove(Engine, "before_cursor_execute", disable)
    owner.execute("UPDATE principals SET status = 'active'")
    with pytest.raises(AuthenticationRequiredError):
        await authenticate(session, token, LIFETIME)


async def test_other_changes_to_a_human_keep_its_sessions(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    token = await open_session(session, OLIVIA, LIFETIME)
    owner.execute("UPDATE principals SET status = 'active'")
    await authenticate(session, token, LIFETIME)


async def test_closing_a_session_leaves_the_others(session: AsyncSession) -> None:
    laptop = await open_session(session, OLIVIA, LIFETIME)
    phone = await open_session(session, OLIVIA, LIFETIME)
    await close_session(session, laptop)
    await close_session(session, laptop)
    with pytest.raises(AuthenticationRequiredError):
        await authenticate(session, laptop, LIFETIME)
    await authenticate(session, phone, LIFETIME)


async def test_a_disabled_human_gets_no_session(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    await open_session(session, OLIVIA, LIFETIME)
    owner.execute("UPDATE principals SET status = 'disabled'")
    with pytest.raises(AccountDisabledError):
        await open_session(session, OLIVIA, LIFETIME)
    assert counts(owner, "browser_sessions") == [1]


async def test_logins_delete_what_has_expired(
    browser: httpx.AsyncClient, provider: FakeProvider, owner: psycopg.Connection
) -> None:
    async with another_browser(browser) as other:
        await log_in(other, provider)
        await start(other, provider)
        owner.execute("UPDATE login_attempts SET expires_at = now()")
        owner.execute("UPDATE browser_sessions SET expires_at = now()")
        await start(other, provider)
        await log_in(browser, provider)
    assert counts(owner, "login_attempts", "browser_sessions") == [1, 1]


# What the database refuses by itself


async def visible(session: AsyncSession) -> list[int]:
    """What a query that forgets every filter returns."""
    return [
        await session.scalar(text(f"SELECT count(*) FROM {table}")) or 0  # noqa: S608
        for table in TABLES
    ]


async def test_each_context_shows_only_its_own_rows(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    token = await open_session(session, OLIVIA, LIFETIME)
    await open_session(session, BEN, LIFETIME)
    owner.execute(
        "INSERT INTO login_attempts VALUES ('\\x01', '\\x02', 'n', now() + interval '1 hour')"
    )
    async with session.begin():
        assert await visible(session) == [0, 0, 0, 0, 0]
    async with credential_transaction(session, "unknown"):
        assert await visible(session) == [0, 0, 0, 0, 0]
    async with credential_transaction(session, token):
        assert await visible(session) == [1, 0, 0, 0, 1]
    async with login_transaction(session, OLIVIA.issuer, OLIVIA.subject):
        assert await visible(session) == [0, 0, 1, 0, 0]


INSERT_PRINCIPAL = "INSERT INTO principals (id, kind, status) VALUES (:id, 'human', 'active')"


@pytest.mark.parametrize(
    "statement",
    [
        INSERT_PRINCIPAL.replace(":id", "uuidv7()"),
        INSERT_PRINCIPAL.replace("human", "agent"),
        INSERT_PRINCIPAL.replace("active", "disabled"),
        "INSERT INTO human_identities (principal_id, kind, display_name) "
        "VALUES (uuidv7(), 'human', 'x')",
        "INSERT INTO external_identities (issuer, subject, principal_id) "
        "VALUES ('https://login.example.com', 'ben', :id)",
        # Olivia's login must not open a session for anyone else.
        "INSERT INTO browser_sessions "
        "(digest, principal_id, expires_at, absolute_expires_at, principal_epoch) "
        "VALUES (iam_current_credential(), :id, now(), now(), 0)",
        "UPDATE browser_sessions SET principal_epoch = principal_epoch + 1",
        "UPDATE principals SET session_epoch = 0",
        "UPDATE browser_sessions SET principal_id = :id",
        "UPDATE browser_sessions SET absolute_expires_at = now()",
        "UPDATE external_identities SET principal_id = :id",
        "DELETE FROM external_identities",
        "UPDATE login_attempts SET expires_at = now()",
        "UPDATE principals SET status = 'active'",
    ],
)
async def test_a_login_cannot_write_anything_else(session: AsyncSession, statement: str) -> None:
    await open_session(session, OLIVIA, LIFETIME)
    someone = PrincipalId(uuid4())

    async def write() -> None:
        async with login_transaction(session, OLIVIA.issuer, OLIVIA.subject):
            await identify(session, someone, "new-token")
            await session.execute(text(statement), {"id": someone} if ":id" in statement else {})

    await refused(write())


async def test_nobody_is_created_outside_a_login(session: AsyncSession) -> None:
    someone = PrincipalId(uuid4())

    async def write() -> None:
        async with session.begin():
            await session.execute(
                text("SELECT set_config('navis.principal_id', :id, true)"), {"id": str(someone)}
            )
            await session.execute(text(INSERT_PRINCIPAL), {"id": someone})

    await refused(write())


async def refused(write: Awaitable[None]) -> None:
    with pytest.raises(DBAPIError) as refusal:
        await write
    assert isinstance(refusal.value.orig, psycopg.errors.InsufficientPrivilege)
