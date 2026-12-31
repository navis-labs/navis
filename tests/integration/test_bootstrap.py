"""A server without a login provider, set up and used through the real commands."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path
from typing import LiteralString
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.api import (
    AlreadyBootstrappedError,
    NotRecoverableError,
    OrganizationKind,
    ProvisionedOwner,
    authenticate_credential,
    bootstrap,
    recover_owner,
)
from navis.platform.config import Settings
from navis.platform.database import Database
from tests.support.oidc import REDIRECT_URI, FakeProvider, log_in, oidc_settings
from tests.support.people import attempt, refused, rows, split_token
from tests.support.process import Computer, admin_variables, serving

DAY = timedelta(days=1)
EVERYTHING: LiteralString = (
    "SELECT (SELECT count(*) FROM principals), (SELECT count(*) FROM organizations), "
    "(SELECT array_agg(m::text ORDER BY m) FROM memberships m), "
    "(SELECT array_agg(c::text ORDER BY c) FROM human_credentials c), "
    "(SELECT count(*) FROM security_events)"
)


@pytest.fixture
async def session(
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    operator: Settings,
) -> AsyncGenerator[AsyncSession]:
    database = Database(operator)
    async with database.session() as session:
        yield session
    await database.close()


async def set_up(session: AsyncSession) -> tuple[ProvisionedOwner, str]:
    return await bootstrap(
        session,
        display_name="Priya Raman",
        organization_name="Priya's workspace",
        kind=OrganizationKind.PERSONAL,
        lifetime=DAY,
    )


async def test_a_solo_developer_needs_nothing_but_their_own_server(
    settings: Settings, operator: Settings, owner: psycopg.Connection, tmp_path: Path
) -> None:
    computer = Computer(tmp_path / "home", **admin_variables(settings, operator))
    created = await computer.run(
        "navis.app.admin", "bootstrap", "--name", "Priya Raman", "--organization", "Workshop"
    )
    assert created.returncode == 0, created.stderr
    secret = created.stdout.strip()
    assert secret.startswith("navis_human_")
    assert secret not in created.stderr

    log = tmp_path / "server.log"
    with serving(settings, log) as server:
        told = await computer.navis("login", "--server", server, stdin=created.stdout)
        assert told == f"Logged in to {server} as Priya Raman.\n"
        who, listed = await asyncio.gather(computer.navis("whoami"), computer.navis("orgs"))
        assert "Allows agents:manage, agents:read, members:manage" in who
        (line,) = listed.splitlines()
        organization, *rest = line.split("  ")
        assert rest == ["owner", "personal", "Workshop"]

        human = {"Authorization": f"Bearer {secret}"}
        async with httpx.AsyncClient(base_url=f"{server}/v1", timeout=30) as api:
            agents = f"/organizations/{organization}/agents"
            scope = {"permissions": ["organization:read"]}
            new = await api.post(agents, headers=human, json={"name": "Bot"} | scope)
            credentials = f"{agents}/{new.json()['id']}/credentials"
            issued = await api.post(
                credentials, headers=human, json=scope | {"expires_in_seconds": 3600}
            )
            agent = {"Authorization": f"Bearer {issued.json()['token']}"}
            assert (await api.get("/agents/me", headers=agent)).json()["name"] == "Bot"
            path = f"{credentials}/{issued.json()['id']}"
            assert (await api.delete(path, headers=human)).status_code == 204
            assert (await api.get("/agents/me", headers=agent)).status_code == 401

            assert "no longer works" in await computer.navis("renew", "--days", "7")
            assert (await api.get("/me", headers=human)).status_code == 401
        active = [" active " in line for line in (await computer.navis("credentials")).splitlines()]
        assert active == [False, True]
        await computer.navis("revoke")
        assert "not logged in" in await computer.navis("whoami", fails=True)
    assert split_token(secret)[1] not in log.read_text()
    assert rows(owner, "SELECT count(*) FROM human_credentials WHERE revoked_at IS NULL") == [(0,)]


async def test_someone_who_logs_in_with_a_provider_uses_the_same_commands(
    settings: Settings,
    owner: psycopg.Connection,  # noqa: ARG001, creates the tables
    provider: FakeProvider,
    tmp_path: Path,
) -> None:
    login = {f"NAVIS_{name.upper()}": value for name, value in oidc_settings(provider).items()}
    computer = Computer(tmp_path / "home")
    with serving(
        settings, tmp_path / "server.log", NAVIS_ORGANIZATION_CREATORS="everyone", **login
    ) as server:
        origin = REDIRECT_URI.removesuffix("/v1/auth/callback")
        async with httpx.AsyncClient(
            base_url=server, headers={"Origin": origin}, timeout=30
        ) as browser:
            assert (await log_in(browser, provider)).status_code == 302
            body = {"kind": "shared", "name": "Northwind Labs"}
            company = (await browser.post("/v1/organizations", json=body)).json()["id"]
            path = f"/v1/organizations/{company}/credentials"
            wanted = {"permissions": ["organization:read"], "expires_in_seconds": 3600}
            other_site = {"Origin": "https://attacker.example"}
            assert (await browser.post(path, json=wanted, headers=other_site)).status_code == 403
            issued = (await browser.post(path, json=wanted)).json()

            stolen = await computer.navis(
                "login", "--server", server, stdin="navis_human_x", fails=True
            )
            assert "invalid_credential" in stolen
            await computer.navis("login", "--server", server, stdin=issued["token"])
            assert "Olivia Owner" in await computer.navis("whoami")
            assert "Northwind Labs" in await computer.navis("orgs")
            assert (await browser.delete(f"{path}/{issued['id']}")).status_code == 204
        assert "invalid_credential" in await computer.navis("orgs", fails=True)
        assert "Removed" in await computer.navis("logout")
        assert not (tmp_path / "home" / "navis" / "credential").exists()


# Bootstrap


async def test_simultaneous_bootstraps_create_one_owner(
    session: AsyncSession, operator: Settings, owner: psycopg.Connection
) -> None:
    database = Database(operator)

    async def another() -> tuple[ProvisionedOwner, str] | None:
        async with database.session() as own:
            try:
                return await set_up(own)
            except AlreadyBootstrappedError:
                return None

    outcomes = await asyncio.gather(*(another() for _ in range(4)))
    await database.close()
    ((created, token),) = [outcome for outcome in outcomes if outcome is not None]
    assert rows(owner, "SELECT principal_id, organization_id, role, status FROM memberships") == [
        (created.principal_id, created.organization_id, "owner", "active")
    ]
    assert rows(
        owner,
        "SELECT action, actor_id = target_id, human_credential_id, "
        "operator_login LIKE 'navis_test_login_%', position(changes::text in 'navis_') "
        "FROM security_events ORDER BY id",
    ) == [
        ("organization.created", None, None, True, 0),
        ("human_credential.issued", True, created.credential.id, True, 0),
    ]
    before = rows(owner, EVERYTHING)
    with pytest.raises(AlreadyBootstrappedError):
        await set_up(session)
    assert rows(owner, EVERYTHING) == before
    assert token not in str(before)


async def test_bootstrap_is_all_or_nothing(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    owner.execute("REVOKE INSERT (action) ON security_events FROM navis_operator")
    with pytest.raises(DBAPIError):
        await set_up(session)
    assert rows(owner, EVERYTHING) == [(0, 0, None, None, 0)]
    assert rows(owner, "SELECT count(*) FROM deployment") == [(0,)]


async def test_only_an_operator_can_bootstrap_or_recover(
    settings: Settings,
    unsafe: Settings,
    owner: psycopg.Connection,
    tmp_path: Path,
) -> None:
    """Whoever has the server's own login, or one that can do too much, is refused."""
    creation = ("bootstrap", "--name", "Eve", "--organization", "Mine")
    for login, arguments, reason in (
        (settings, creation, "does not belong to navis_operator"),
        (settings, ("recover-owner",), "does not belong to navis_operator"),
        (unsafe, creation, "too many privileges"),
    ):
        computer = Computer(tmp_path, **admin_variables(settings, login))
        result = await computer.run("navis.app.admin", *arguments)
        assert (result.returncode, result.stdout) == (1, "")
        assert reason in result.stderr
        assert "Traceback" not in result.stderr
    assert rows(owner, EVERYTHING) == [(0, 0, None, None, 0)]


# Recovery


async def test_recovery_replaces_every_credential_and_nothing_else(
    session: AsyncSession, database: Database, owner: psycopg.Connection
) -> None:
    created, lost = await set_up(session)
    members = rows(owner, "SELECT m::text FROM memberships m")
    recovered, token = await recover_owner(session, lifetime=DAY)
    assert (recovered.principal_id, recovered.organization_id) == (
        created.principal_id,
        created.organization_id,
    )
    assert rows(owner, "SELECT m::text FROM memberships m") == members
    async with database.session() as requests:
        access = await authenticate_credential(requests, token)
        assert access.principal_id == created.principal_id
        with pytest.raises(Exception, match="not valid"):
            await authenticate_credential(requests, lost)
    assert rows(
        owner,
        "SELECT action, human_credential_id, operator_login IS NOT NULL FROM security_events "
        "WHERE action LIKE 'human%' ORDER BY id",
    ) == [
        ("human_credential.issued", created.credential.id, True),
        ("human_credential.revoked", created.credential.id, True),
        ("human_credential.issued", recovered.credential.id, True),
    ]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE memberships SET role = 'admin'",
        "UPDATE memberships SET status = 'removed'",
        "UPDATE principals SET status = 'disabled'",
        "UPDATE organizations SET status = 'suspended'",
    ],
)
async def test_recovery_restores_no_role(
    session: AsyncSession, owner: psycopg.Connection, change: LiteralString
) -> None:
    with pytest.raises(NotRecoverableError):
        await recover_owner(session, lifetime=DAY)  # before there is anyone to recover
    await set_up(session)
    owner.execute(change)
    before = rows(owner, EVERYTHING)
    with pytest.raises(NotRecoverableError):
        await recover_owner(session, lifetime=DAY)
    assert rows(owner, EVERYTHING) == before


async def test_an_operator_can_touch_no_other_human_or_organization(
    session: AsyncSession, owner: psycopg.Connection
) -> None:
    """Even with SQL of their own, claiming to be someone who owns another organization."""
    created, _ = await set_up(session)
    olivia, acme = uuid4(), uuid4()
    owner.execute(
        "INSERT INTO principals (id, kind, status) VALUES (%(olivia)s, 'human', 'active');"
        "INSERT INTO human_identities VALUES (%(olivia)s, 'human', 'Olivia Owner');"
        "INSERT INTO organizations (id, kind, name) VALUES (%(acme)s, 'shared', 'Acme');"
        "INSERT INTO memberships (organization_id, principal_id, role, status) "
        "VALUES (%(acme)s, %(olivia)s, 'owner', 'active')".replace("%(olivia)s", f"'{olivia}'")  # pyright: ignore[reportArgumentType]
        .replace("%(acme)s", f"'{acme}'")
        .encode()
    )
    credential = (
        "INSERT INTO human_credentials (id, principal_id, organization_id, digest, permissions, "
        "principal_epoch, membership_epoch, expires_at) "
        "VALUES (:new, :actor, :organization, '\\x00', '{}', 0, 0, now() + interval '1 day')"
    )
    human = "INSERT INTO principals (id, kind, status) VALUES (:new, 'human', 'active')"
    member = (
        "INSERT INTO memberships (organization_id, principal_id, role, status) "
        "VALUES (:organization, :actor, 'owner', 'active')"
    )
    organization = "INSERT INTO organizations (id, kind, name) VALUES (:new, 'shared', 'Mine')"
    new = {"new": uuid4()}
    for organization_id, actor, *statements in (
        (acme, olivia, credential),
        (acme, new["new"], human),
        (new["new"], olivia, organization),
        (acme, created.principal_id, member),
        (acme, olivia, "UPDATE memberships SET role = 'owner'"),
        (acme, olivia, "UPDATE principals SET status = 'active'"),
        (acme, olivia, "UPDATE organizations SET name = 'Mine'"),
        (acme, olivia, "SELECT display_name FROM human_identities"),
        (acme, olivia, "SELECT * FROM security_events"),
        (acme, olivia, "SELECT email FROM invitations"),
        (acme, olivia, "SELECT * FROM agents"),
        (acme, olivia, "DELETE FROM deployment"),
    ):
        await refused(attempt(session, organization_id, actor, *statements, others=new))
    own = UUID(str(created.organization_id))
    assert await attempt(session, own, created.principal_id, credential, others=new) == 1
