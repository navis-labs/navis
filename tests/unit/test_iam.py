"""Authorization decisions that need no database."""

import re
from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid7

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam import errors
from navis.iam.api import (
    AccessContext,
    AgentAccess,
    CreationPolicy,
    OrganizationCreationDeniedError,
    OrganizationId,
    OrganizationKind,
    Permission,
    PermissionDeniedError,
    PresentedCredential,
    PrincipalId,
    Role,
    create_organization,
    rename_organization,
    update_membership,
)
from navis.platform.database import Database
from navis.platform.errors import AppError
from tests.support.app import make_settings

READ = {Permission.READ_ORGANIZATION, Permission.READ_MEMBERS, Permission.READ_AGENTS}
MANAGE = {Permission.UPDATE_ORGANIZATION, Permission.MANAGE_MEMBERS, Permission.MANAGE_AGENTS}


def access_as(role: Role) -> AccessContext:
    return AccessContext(PrincipalId(uuid7()), OrganizationId(uuid7()), role)


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    """Its database is unreachable, so any query fails with a different error."""
    database = Database(make_settings())
    async with database.session() as session:
        yield session
    await database.close()


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        (Role.MEMBER, READ),
        (Role.ADMIN, READ | MANAGE),
        (Role.OWNER, READ | MANAGE | {Permission.MANAGE_OWNERS}),
    ],
)
def test_each_role_has_exactly_these_permissions(role: Role, allowed: set[Permission]) -> None:
    access = access_as(role)
    assert {permission for permission in Permission if access.allows(permission)} == allowed


def test_a_humans_credential_only_narrows_their_role() -> None:
    ceiling = frozenset({Permission.READ_ORGANIZATION, Permission.MANAGE_OWNERS})
    presented = PresentedCredential(uuid7(), ceiling, datetime.now(UTC), b"secret-digest")
    allowed = {
        role: AccessContext(
            PrincipalId(uuid7()), OrganizationId(uuid7()), role, credential=presented
        )
        for role in Role
    }
    assert allowed[Role.OWNER].permissions == ceiling
    assert allowed[Role.ADMIN].permissions == {Permission.READ_ORGANIZATION}
    assert not allowed[Role.MEMBER].allows(Permission.MANAGE_OWNERS)
    assert "secret-digest" not in repr(allowed)


def test_an_agent_has_exactly_the_permissions_it_was_given() -> None:
    given = frozenset({Permission.READ_ORGANIZATION})
    presented = PresentedCredential(uuid7(), given, datetime.now(UTC), b"secret-digest")
    agent = AgentAccess(PrincipalId(uuid7()), OrganizationId(uuid7()), credential=presented)
    assert {permission for permission in Permission if agent.allows(permission)} == given
    assert "secret-digest" not in repr(agent)


def test_an_access_context_cannot_be_changed() -> None:
    access = access_as(Role.MEMBER)
    with pytest.raises(FrozenInstanceError):
        access.role = Role.OWNER  # pyright: ignore[reportAttributeAccessIssue]


async def test_a_role_without_the_permission_is_refused_before_any_query(
    session: AsyncSession,
) -> None:
    access = access_as(Role.MEMBER)
    with pytest.raises(PermissionDeniedError):
        await rename_organization(session, access, "New name")
    with pytest.raises(PermissionDeniedError):
        await update_membership(session, access, access.principal_id, role=Role.OWNER)


async def test_only_whom_the_deployment_names_may_create_organizations(
    session: AsyncSession,
) -> None:
    founder, other = PrincipalId(uuid7()), PrincipalId(uuid7())
    CreationPolicy("everyone").require(other)
    listed = CreationPolicy(frozenset({founder}))
    listed.require(founder)
    for policy in (listed, CreationPolicy(frozenset())):
        with pytest.raises(OrganizationCreationDeniedError):
            await create_organization(
                session, other, policy, kind=OrganizationKind.SHARED, name="Northwind"
            )


def test_the_documentation_lists_every_error_code() -> None:
    document = Path(__file__).parents[2] / "docs/architecture/identity-and-access.md"
    section = document.read_text(encoding="utf-8").split("\n## Error codes\n")[1].split("\n## ")[0]
    documented = re.findall(r"^\| (\d{3}) \| `(\w+)` \|", section, re.MULTILINE)
    existing = [
        (str(int(error.status)), error.code)
        for error in vars(errors).values()
        if isinstance(error, type) and issubclass(error, AppError) and error is not AppError
    ]
    assert sorted(documented) == sorted(existing)
