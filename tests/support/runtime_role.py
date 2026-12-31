"""The database roles that docs/adr/0006-database-roles.md decides on.

Neon's default role bypasses row-level security, so a test that uses it for requests or migrations
proves nothing about how they behave in production.
"""

import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import LiteralString

from psycopg import sql
from sqlalchemy.engine import make_url

from tests.support.connection import SharedConnection
from tests.support.redaction import hide

MIGRATION_ROLE = "navis_migrator"
RUNTIME_GROUP = "navis_runtime"
OPERATOR_GROUP = "navis_operator"

# Neon accepts passwords only as plain text. PostgreSQL lets everyone connect to a new database and
# create temporary tables in it. The owner's own memberships let the tests observe connections of
# the logins and clean up after them. They give the logins nothing.
_CREATE_RUNTIME: LiteralString = """
CREATE ROLE {group} NOLOGIN;
CREATE ROLE {login} LOGIN PASSWORD {password};
GRANT {group} TO {login} WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
GRANT {group}, {login} TO CURRENT_USER WITH INHERIT TRUE;
REVOKE ALL ON DATABASE {database} FROM PUBLIC;
GRANT CONNECT ON DATABASE {database} TO {group};
"""
_CREATE_MIGRATOR: LiteralString = """
CREATE ROLE {login} LOGIN PASSWORD {password};
GRANT {login} TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
GRANT CONNECT ON DATABASE {database} TO {login};
ALTER SCHEMA public OWNER TO {login};
"""
# DROP OWNED also revokes what the roles were granted.
_DROP_RUNTIME: LiteralString = "DROP OWNED BY {group}, {login}; DROP ROLE {group}, {login};"
_DROP_MIGRATOR: LiteralString = "DROP OWNED BY {login} CASCADE; DROP ROLE {login};"


@dataclass(frozen=True)
class RuntimeRole:
    group: str  # holds the privileges
    login: str
    url: str = field(repr=False)  # the direct endpoint


@contextmanager
def restricted_login(owner: SharedConnection, group: str | None = None) -> Generator[RuntimeRole]:
    """Create a login without privileges on any table, and drop it afterwards."""
    suffix = secrets.token_hex(4)
    group, login = group or f"navis_test_runtime_{suffix}", f"navis_test_login_{suffix}"
    with _provisioned(owner, login, _CREATE_RUNTIME, _DROP_RUNTIME, group=group) as url:
        yield RuntimeRole(group, login, url)


@contextmanager
def migration_login(owner: SharedConnection) -> Generator[str]:
    """Create the login that owns the schema, return its direct URL, and drop it afterwards."""
    with _provisioned(owner, MIGRATION_ROLE, _CREATE_MIGRATOR, _DROP_MIGRATOR) as url:
        yield url


@contextmanager
def _provisioned(
    owner: SharedConnection, login: str, create: LiteralString, drop: LiteralString, **roles: str
) -> Generator[str]:
    password = secrets.token_urlsafe(32)
    hide(password)
    url = make_url(owner.url).set(username=login, password=password)
    names = {
        **{key: sql.Identifier(role) for key, role in roles.items()},
        "login": sql.Identifier(login),
        "database": sql.Identifier(url.database or ""),
        "password": sql.Literal(password),
    }
    # PostgreSQL runs what arrives in one message as one transaction, so that a failure never leaves
    # a part of the roles.
    owner.get().execute(sql.SQL(create).format(**names))
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        owner.get().execute(sql.SQL(drop).format(**names))
