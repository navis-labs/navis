"""What the restricted login may not do, and proof that an unsafe one would be noticed."""

from typing import LiteralString

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text

from navis.platform.database import Database
from tests.support.connection import SharedConnection
from tests.support.neon import pooled
from tests.support.runtime_role import MIGRATION_ROLE, RuntimeRole, restricted_login

INSUFFICIENT_PRIVILEGE = "42501"

# Every way in which a login, or the group it belongs to, exceeds what requests need.
EXCESS_PRIVILEGES = """
WITH role AS (SELECT * FROM pg_roles WHERE rolname IN (%(login)s, %(group)s))
SELECT 'has ' || attribute FROM role CROSS JOIN LATERAL (VALUES
    ('SUPERUSER', rolsuper), ('BYPASSRLS', rolbypassrls), ('CREATEROLE', rolcreaterole),
    ('CREATEDB', rolcreatedb), ('REPLICATION', rolreplication)
) AS attributes (attribute, is_held)
WHERE is_held
UNION ALL
-- Attributes such as BYPASSRLS are not inherited, but SET ROLE activates them.
SELECT 'is a member of ' || pg_get_userbyid(roleid)
FROM pg_auth_members JOIN role ON member = role.oid
WHERE roleid NOT IN (SELECT oid FROM role) OR set_option OR admin_option
UNION ALL
SELECT 'owns ' || pg_describe_object(classid, objid, objsubid)
FROM pg_shdepend JOIN role ON refobjid = role.oid
WHERE refclassid = 'pg_authid'::regclass AND deptype = 'o'
UNION ALL
SELECT 'may change the database' FROM role
WHERE has_database_privilege(role.oid, current_database(), 'CREATE, TEMPORARY')
UNION ALL
SELECT 'may create in ' || nspname FROM pg_namespace, role
WHERE has_schema_privilege(role.oid, pg_namespace.oid, 'CREATE')
UNION ALL
SELECT 'may do more than read and write rows of ' || relname FROM pg_class, role
WHERE relkind IN ('r', 'p')
  AND has_table_privilege(role.oid, pg_class.oid, 'TRUNCATE, REFERENCES, TRIGGER, MAINTAIN')
"""


def excess_privileges(connection: psycopg.Connection, login: str, group: str) -> set[str]:
    rows = connection.execute(EXCESS_PRIVILEGES, {"login": login, "group": group})
    return {problem for (problem,) in rows}


async def test_requests_log_in_as_the_restricted_role_through_the_pooler(
    database: Database, runtime_role: RuntimeRole
) -> None:
    async with database.session() as session:
        raw = await (await session.connection()).get_raw_connection()
        assert raw.driver_connection is not None
        assert "-pooler." in raw.driver_connection.info.host
        users = (await session.execute(text("SELECT session_user, current_user"))).one()
    assert tuple(users) == (runtime_role.login, runtime_role.login)


@pytest.mark.usefixtures("tenant_notes")
def test_the_restricted_login_has_no_excess_privileges(runtime_role: RuntimeRole) -> None:
    with psycopg.connect(pooled(runtime_role.url)) as connection:
        assert excess_privileges(connection, runtime_role.login, runtime_role.group) == set()
        active = connection.execute("SELECT row_security_active('tenant_notes')").fetchone()
    assert active == (True,)


@pytest.mark.usefixtures("migrated")
def test_migrations_give_the_restricted_login_no_excess_privileges(
    runtime_role: RuntimeRole,
) -> None:
    with psycopg.connect(runtime_role.url) as connection:
        assert excess_privileges(connection, runtime_role.login, runtime_role.group) == set()


@pytest.mark.usefixtures("migrated")
def test_the_operators_login_has_no_excess_privileges_and_serves_no_requests(
    operator_role: RuntimeRole,
) -> None:
    with psycopg.connect(operator_role.url, autocommit=True) as connection:
        found = excess_privileges(connection, operator_role.login, operator_role.group)
        assert found == set()
        for table in ("external_identities", "login_attempts", "agents"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(sql.SQL("SELECT FROM {}").format(sql.Identifier(table)))
        # Nobody's rows without a context, and the application's login has no more than before.
        assert connection.execute("SELECT id FROM principals").rowcount == 0
        member = "SELECT pg_has_role('navis_runtime', 'navis_operator', 'MEMBER')"
        assert connection.execute(member).fetchone() == (False,)


def test_migrations_run_as_the_approved_role(
    migrated: psycopg.Connection, migration_url: str
) -> None:
    owners = migrated.execute(
        "SELECT DISTINCT relowner::regrole::text FROM pg_class "
        "WHERE relnamespace = 'public'::regnamespace"
    ).fetchall()
    assert owners == [(MIGRATION_ROLE,)]
    migrated.execute("INSERT INTO organizations (kind, name) VALUES ('shared', 'Acme')")
    with psycopg.connect(migration_url) as connection:
        held = excess_privileges(connection, MIGRATION_ROLE, MIGRATION_ROLE)
        assert not [problem for problem in held if problem.startswith(("has ", "is a member"))]
        # It owns the table, and still sees nothing without a context.
        assert connection.execute("SELECT FROM organizations").rowcount == 0


def test_the_default_role_of_neon_is_unsafe_for_requests(tenant_notes: psycopg.Connection) -> None:
    owner = tenant_notes.info.user
    assert "has BYPASSRLS" in excess_privileges(tenant_notes, owner, owner)
    active = tenant_notes.execute("SELECT row_security_active('tenant_notes')").fetchone()
    assert active == (False,)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("ALTER ROLE {login} BYPASSRLS", "has BYPASSRLS"),
        ("ALTER ROLE {group} CREATEROLE", "has CREATEROLE"),
        (
            "CREATE ROLE navis_test_other NOLOGIN;"
            "GRANT navis_test_other TO {login} WITH INHERIT FALSE, SET TRUE",
            "is a member of navis_test_other",
        ),
        (
            "CREATE ROLE navis_test_other NOLOGIN; GRANT navis_test_other TO {group}",
            "is a member of navis_test_other",
        ),
        ("GRANT {group} TO {login} WITH SET TRUE", "is a member of {group}"),
        ("GRANT {group} TO {login} WITH ADMIN TRUE", "is a member of {group}"),
        (
            "GRANT {login} TO CURRENT_USER WITH SET TRUE;"
            "GRANT CREATE ON SCHEMA public TO {login};"
            "ALTER TABLE tenant_notes OWNER TO {login}",
            "owns table tenant_notes",
        ),
        ("GRANT TEMPORARY ON DATABASE navis_test TO PUBLIC", "may change the database"),
        ("GRANT CREATE ON SCHEMA public TO {group}", "may create in public"),
        (
            "GRANT TRUNCATE ON tenant_notes TO {group}",
            "may do more than read and write rows of tenant_notes",
        ),
    ],
)
def test_an_unsafe_configuration_is_reported(
    tenant_notes: psycopg.Connection,
    runtime_role: RuntimeRole,
    change: LiteralString,
    problem: str,
) -> None:
    names = {"login": runtime_role.login, "group": runtime_role.group}
    identifiers = {key: sql.Identifier(name) for key, name in names.items()}
    with tenant_notes.transaction(force_rollback=True):
        tenant_notes.execute(sql.SQL(change).format(**identifiers))
        assert problem.format(**names) in excess_privileges(tenant_notes, **names)


@pytest.mark.parametrize(
    "attempts",
    [
        pytest.param(
            [
                "ALTER TABLE tenant_notes DISABLE ROW LEVEL SECURITY",
                "ALTER TABLE tenant_notes NO FORCE ROW LEVEL SECURITY",
                "ALTER POLICY tenant ON tenant_notes USING (true) WITH CHECK (true)",
                "DROP POLICY tenant ON tenant_notes",
                "CREATE POLICY everything ON tenant_notes USING (true)",
                "SET row_security = off; SELECT * FROM tenant_notes",
            ],
            id="weaken row-level security",
        ),
        pytest.param(
            [
                "TRUNCATE tenant_notes",
                "DROP TABLE tenant_notes",
                "ALTER TABLE tenant_notes OWNER TO {login}",
                "CREATE TABLE public.other (id int)",
                "CREATE TEMPORARY TABLE other (id int)",
                "CREATE SCHEMA other",
                "CREATE DATABASE navis_test_other",
            ],
            id="change the schema",
        ),
        pytest.param(
            [
                "SET ROLE {owner}",
                "SET SESSION AUTHORIZATION {owner}",
                "SET ROLE {group}",
                "SET ROLE {migrator}",
                "GRANT {owner} TO {login}",
                "ALTER ROLE {login} BYPASSRLS",
                "ALTER ROLE {login} CREATEROLE",
                "CREATE ROLE navis_test_other",
            ],
            id="gain privileges",
        ),
    ],
)
def test_the_restricted_login_cannot(
    tenant_notes: psycopg.Connection, runtime_role: RuntimeRole, attempts: list[LiteralString]
) -> None:
    names = {
        "owner": sql.Identifier(tenant_notes.info.user),
        "login": sql.Identifier(runtime_role.login),
        "group": sql.Identifier(runtime_role.group),
        "migrator": sql.Identifier(MIGRATION_ROLE),
    }
    outcomes: dict[str, str | None] = {}
    # Direct, because the pooler would keep the effect of an accepted SET for other clients.
    with psycopg.connect(runtime_role.url, autocommit=True) as connection:
        for attempt in attempts:
            try:
                connection.execute(sql.SQL(attempt).format(**names))
                outcomes[attempt] = "accepted"
            except psycopg.Error as error:
                outcomes[attempt] = error.sqlstate
    assert outcomes == dict.fromkeys(attempts, INSUFFICIENT_PRIVILEGE)


def test_the_roles_are_dropped_even_after_a_failure(
    admin_connection: SharedConnection, empty_database: psycopg.Connection
) -> None:
    created: list[RuntimeRole] = []

    def existing() -> int:
        names = [created[0].group, created[0].login]
        query = "SELECT FROM pg_roles WHERE rolname = ANY(%s)"
        return empty_database.execute(query, [names]).rowcount

    def fail_halfway() -> None:
        with restricted_login(admin_connection) as role:
            created.append(role)
            assert existing() == 2
            # PostgreSQL refuses to drop a role that still holds a privilege.
            grant = sql.SQL("CREATE TABLE unfinished (); GRANT SELECT ON unfinished TO {}")
            empty_database.execute(grant.format(sql.Identifier(role.group)))
            raise RuntimeError("a test failed")

    with pytest.raises(RuntimeError, match="a test failed"):
        fail_halfway()
    assert existing() == 0
