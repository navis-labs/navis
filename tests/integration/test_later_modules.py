"""Later modules can build on IAM without its internals, and without changing it.

The tables below stand for what an organization may need later: units such as campuses, departments
and teams, people in several of them, and permissions for a single resource. None of it exists yet.
This module imports only `navis.iam.api`, and its policies call only the functions of the schema.
"""

from datetime import timedelta
from typing import LiteralString
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.api import (
    Access,
    MembershipStatus,
    OrganizationAccessDeniedError,
    OrganizationId,
    Permission,
    PrincipalId,
    authenticate_token,
    authorize,
    issue_credential,
    register_agent,
    tenant_transaction,
    update_membership,
)
from navis.platform.database import Database

NORTHWIND, CONTOSO = (OrganizationId(UUID(int=number)) for number in (101, 102))
PRIYA, TOMAS, MEI, JONAS = (PrincipalId(UUID(int=number)) for number in range(1, 5))
CAMPUS, SCIENCE, SAFETY, ELSEWHERE, REPORT = (UUID(int=number) for number in range(201, 206))

PEOPLE: LiteralString = """
INSERT INTO principals (id, kind, status) SELECT id, 'human', 'active' FROM (VALUES
    (uuid '00000000-0000-0000-0000-000000000001'), ('00000000-0000-0000-0000-000000000002'),
    ('00000000-0000-0000-0000-000000000003'), ('00000000-0000-0000-0000-000000000004')) AS v (id);
INSERT INTO human_identities SELECT id, 'human', 'Someone' FROM principals;
INSERT INTO organizations (id, kind, name) VALUES
    ('00000000-0000-0000-0000-000000000065', 'shared', 'Northwind'),
    ('00000000-0000-0000-0000-000000000066', 'shared', 'Contoso');
"""
MODULE: LiteralString = """
CREATE TABLE units (
    organization_id uuid NOT NULL REFERENCES organizations,
    id uuid NOT NULL,
    parent_id uuid,
    PRIMARY KEY (organization_id, id),
    FOREIGN KEY (organization_id, parent_id) REFERENCES units
);
CREATE TABLE unit_members (
    organization_id uuid NOT NULL,
    unit_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    manages boolean NOT NULL DEFAULT false,
    PRIMARY KEY (organization_id, unit_id, principal_id),
    FOREIGN KEY (organization_id, unit_id) REFERENCES units,
    FOREIGN KEY (organization_id, principal_id) REFERENCES memberships
);
CREATE TABLE documents (
    organization_id uuid NOT NULL,
    id uuid NOT NULL,
    unit_id uuid NOT NULL,
    PRIMARY KEY (organization_id, id),
    FOREIGN KEY (organization_id, unit_id) REFERENCES units
);
CREATE TABLE document_readers (
    organization_id uuid NOT NULL,
    document_id uuid NOT NULL,
    principal_id uuid NOT NULL REFERENCES principals, -- a human or an agent
    PRIMARY KEY (organization_id, document_id, principal_id),
    FOREIGN KEY (organization_id, document_id) REFERENCES documents
);
CREATE FUNCTION belongs(uuid) RETURNS boolean LANGUAGE sql STABLE
RETURN $1 = iam_current_organization_id()
    AND (iam_current_role() IS NOT NULL OR iam_current_agent_permissions() IS NOT NULL);
CREATE POLICY tenant ON units USING (belongs(organization_id));
CREATE POLICY tenant ON unit_members USING (belongs(organization_id));
CREATE POLICY tenant ON document_readers USING (belongs(organization_id));
CREATE POLICY readers ON documents USING (
    belongs(organization_id) AND (
        EXISTS (SELECT FROM unit_members m WHERE m.unit_id = documents.unit_id
                AND m.principal_id = iam_current_principal_id())
        OR EXISTS (SELECT FROM document_readers r WHERE r.document_id = documents.id
                   AND r.principal_id = iam_current_principal_id())
    )
);
ALTER TABLE units ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY;
ALTER TABLE unit_members ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY;
ALTER TABLE documents ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY;
ALTER TABLE document_readers ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY;
GRANT SELECT ON units, unit_members, documents, document_readers TO navis_runtime;
"""


@pytest.fixture
def module(migrated: psycopg.Connection, migration_url: str) -> psycopg.Connection:
    migrated.execute(PEOPLE)
    with psycopg.connect(migration_url, autocommit=True) as migration:
        migration.execute(MODULE)
    with migrated.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO memberships (organization_id, principal_id, role, status) "
            "VALUES (%s, %s, %s, 'active')",
            [
                (NORTHWIND, PRIYA, "owner"),
                (NORTHWIND, TOMAS, "admin"),
                (NORTHWIND, MEI, "member"),
                (CONTOSO, JONAS, "owner"),
            ],
        )
        cursor.executemany(
            "INSERT INTO units VALUES (%s, %s, %s)",
            [
                (NORTHWIND, CAMPUS, None),
                (NORTHWIND, SCIENCE, CAMPUS),
                (NORTHWIND, SAFETY, None),
                (CONTOSO, ELSEWHERE, None),
            ],
        )
        cursor.executemany(
            "INSERT INTO unit_members VALUES (%s, %s, %s, %s)",
            [
                (NORTHWIND, SCIENCE, MEI, False),
                (NORTHWIND, SAFETY, MEI, True),  # across the hierarchy, and she manages this one
                (NORTHWIND, CAMPUS, TOMAS, True),
            ],
        )
        cursor.execute("INSERT INTO documents VALUES (%s, %s, %s)", [NORTHWIND, REPORT, SCIENCE])
    return migrated


async def visible(session: AsyncSession, access: Access) -> tuple[int, int, int]:
    """How many units, memberships of units and documents the caller sees."""
    async with tenant_transaction(session, access):
        found = await session.execute(
            text(
                "SELECT (SELECT count(*) FROM units), (SELECT count(*) FROM unit_members), "
                "(SELECT count(*) FROM documents)"
            )
        )
        units, members, documents = found.one()
        return units, members, documents


async def test_units_and_permissions_for_one_resource_fit_on_top(
    module: psycopg.Connection, database: Database
) -> None:
    async with database.session() as session:
        priya, tomas, mei = [
            await authorize(session, person, NORTHWIND) for person in (PRIYA, TOMAS, MEI)
        ]
        jonas = await authorize(session, JONAS, CONTOSO)
        assert await visible(session, mei) == (3, 3, 1)
        assert await visible(session, tomas) == (3, 3, 0)  # an admin, but not of that unit
        assert await visible(session, jonas) == (1, 0, 0)

        scope = {Permission.READ_ORGANIZATION}
        agent = await register_agent(session, priya, name="Reader", permissions=scope)
        _, token = await issue_credential(
            session, priya, agent.id, permissions=scope, lifetime=timedelta(days=1)
        )
        reader = await authenticate_token(session, token)
        assert await visible(session, reader) == (3, 3, 0)
        # A human shares one document with the agent, which still is no member of anything.
        module.execute(
            "INSERT INTO document_readers VALUES (%s, %s, %s)", [NORTHWIND, REPORT, agent.id]
        )
        assert await visible(session, reader) == (3, 3, 1)

        await update_membership(session, priya, MEI, status=MembershipStatus.REMOVED)
        with pytest.raises(OrganizationAccessDeniedError):
            await visible(session, mei)
        assert await visible(session, priya) == (3, 3, 0)  # what she did there keeps her name


@pytest.mark.parametrize(
    ("statement", "values"),
    [
        ("INSERT INTO units VALUES (%s, uuidv7(), %s)", [NORTHWIND, ELSEWHERE]),
        ("INSERT INTO unit_members VALUES (%s, %s, %s)", [NORTHWIND, SCIENCE, JONAS]),
        ("INSERT INTO documents VALUES (%s, uuidv7(), %s)", [NORTHWIND, ELSEWHERE]),
    ],
    ids=["parent", "member", "resource"],
)
def test_nothing_connects_two_organizations(
    module: psycopg.Connection, statement: LiteralString, values: list[UUID]
) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        module.execute(statement, values)
