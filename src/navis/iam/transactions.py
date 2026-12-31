"""The only ways to reach IAM tables, or tables that belong to an organization.

Row-level security reads who is asking from settings that end with the transaction. PostgreSQL
trusts them: they protect against a query that forgets its filter, not against someone who can run
SQL of their own.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Any
from uuid import uuid7

from sqlalchemy import ColumnElement, Row, Select, String, Text, cast, func, select, text, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import (
    Access,
    AccessContext,
    AgentAccess,
    OrganizationId,
    Permission,
    PresentedCredential,
    PrincipalId,
    Role,
)
from navis.iam.errors import OrganizationAccessDeniedError
from navis.iam.models import Organization
from navis.platform.database import LOGIN_IS_RESTRICTED, UnsafeDatabaseRoleError

_NO_CONTEXT = dict.fromkeys(
    ("principal_id", "organization_id", "credential", "human_credential", "issuer", "subject"), ""
)
# The login is judged every time, because a role can change while its connections stay open.
# MATERIALIZED sets the context before the role is looked up in it, without a second round trip.
_BEGIN = text(f"""
WITH context AS MATERIALIZED (
    SELECT set_config('navis.principal_id', :principal_id, true) AS principal_id,
           set_config('navis.organization_id', :organization_id, true) AS organization_id,
           set_config('navis.credential', :credential, true) AS credential,
           set_config('navis.human_credential', :human_credential, true) AS human_credential,
           set_config('navis.issuer', :issuer, true) AS issuer,
           set_config('navis.subject', :subject, true) AS subject,
           {LOGIN_IS_RESTRICTED} AS is_restricted
)
SELECT is_restricted, iam_current_role() AS role,
       CASE WHEN :credential <> '' AND :organization_id <> ''
            THEN iam_current_agent_permissions() END AS permissions
FROM context
""")  # noqa: S608, joins constants only
# One login of the same person at a time, so that two first logins cannot create two people.
_LOCK_LOGIN = text("""
SELECT pg_advisory_xact_lock(
    hashtextextended(CAST(:issuer AS text) || ' ' || CAST(:subject AS text), 0)
)
""")
_IDENTIFY = text("""
SELECT set_config('navis.principal_id', :principal_id, true),
       set_config('navis.credential', :credential, true)
""")

_ENTER = text("SELECT set_config('navis.organization_id', :organization_id, true)")
_ENTER_AS_HUMAN = text("""
WITH context AS MATERIALIZED (
    SELECT set_config('navis.principal_id', :principal_id, true),
           set_config('navis.organization_id', :organization_id, true)
)
SELECT iam_current_role() FROM context
""")
# One at a time, so that the number of someone's credentials can be limited.
_LOCK_PERSON = text("""
SELECT pg_advisory_xact_lock(
    hashtextextended(CAST(:principal_id AS text) || ' ' || CAST(:organization_id AS text), 0)
)
""")
_LOCK_PROVISIONING = text("SELECT pg_advisory_xact_lock(7310442003)")


def digest(secret: str) -> bytes:
    """What is stored instead of a secret. Our secrets are random, so they need no slow hash."""
    return sha256(secret.encode()).digest()


@asynccontextmanager
async def identity_transaction(
    session: AsyncSession, principal_id: PrincipalId
) -> AsyncGenerator[None]:
    """Before an organization is chosen: shows only the principal's own identity and memberships."""
    async with _transaction(session, principal_id=str(principal_id)):
        yield


@asynccontextmanager
async def credential_transaction(session: AsyncSession, secret: str) -> AsyncGenerator[None]:
    """Before the caller is known: shows only the login attempt or session that `secret` opens."""
    async with _transaction(session, credential=digest(secret).hex()):
        yield


@asynccontextmanager
async def login_transaction(
    session: AsyncSession, issuer: str, subject: str
) -> AsyncGenerator[None]:
    """After the provider has identified someone: shows only that external identity."""
    async with _transaction(session, issuer=issuer, subject=subject):
        await session.execute(_LOCK_LOGIN, {"issuer": issuer, "subject": subject})
        yield


async def identify(session: AsyncSession, principal_id: PrincipalId, token: str) -> None:
    """Inside `login_transaction`: name the principal who logs in and the session's token."""
    values = {"principal_id": str(principal_id), "credential": digest(token).hex()}
    await session.execute(_IDENTIFY, values)


@asynccontextmanager
async def tenant_transaction(session: AsyncSession, access: Access) -> AsyncGenerator[None]:
    """Shows only one organization, and only while the principal may still do the same in it.

    Commits on success and rolls back on any exception. Call no external service inside it.
    """
    presented: dict[str, str] = {}
    match access:
        case AgentAccess(credential=PresentedCredential(digest=presented_digest)):
            presented["credential"] = presented_digest.hex()
        case AccessContext(credential=PresentedCredential(digest=presented_digest)):
            presented["human_credential"] = presented_digest.hex()
        case _:
            pass
    async with _transaction(
        session,
        principal_id=str(access.principal_id),
        organization_id=str(access.organization_id),
        **presented,
    ) as current:
        match access:
            case AccessContext(role=role):
                is_current = current.role == role
            case AgentAccess():
                is_current = _parse(current.permissions) == access.permissions
            case _:
                is_current = False
        if not is_current:
            raise OrganizationAccessDeniedError
        yield


@asynccontextmanager
async def exclusive_transaction(
    session: AsyncSession, access: AccessContext
) -> AsyncGenerator[None]:
    """A `tenant_transaction` for changes to who may do what: one at a time per organization.

    So two owners cannot remove each other, and nobody acts with a role lost while waiting.
    """
    async with tenant_transaction(session, access):
        await session.execute(
            select(Organization.id)
            .where(Organization.id == access.organization_id)
            .with_for_update(key_share=True)
        )
        await _check_again(session, access)
        yield


@asynccontextmanager
async def personal_transaction(
    session: AsyncSession, access: AccessContext
) -> AsyncGenerator[None]:
    """A `tenant_transaction` for a human's own credentials: one at a time for each human."""
    async with tenant_transaction(session, access):
        await session.execute(_LOCK_PERSON, _name(access.principal_id, access.organization_id))
        await _check_again(session, access)
        yield


@asynccontextmanager
async def human_credential_transaction(session: AsyncSession, token: str) -> AsyncGenerator[None]:
    """Before the human is known: shows only the credential that `token` is."""
    async with _transaction(session, human_credential=digest(token).hex()):
        yield


@asynccontextmanager
async def provisioning_transaction(session: AsyncSession) -> AsyncGenerator[None]:
    """For operators, one at a time. Needs a login that belongs to navis_operator."""
    async with _transaction(session):
        await session.execute(_LOCK_PROVISIONING)
        yield


@asynccontextmanager
async def invitation_transaction(
    session: AsyncSession, principal_id: PrincipalId, token: str
) -> AsyncGenerator[None]:
    """Shows the principal and the invitation that `token` opens."""
    async with _transaction(
        session, principal_id=str(principal_id), credential=digest(token).hex()
    ):
        yield


async def enter_organization(session: AsyncSession, organization_id: OrganizationId) -> None:
    """Inside `invitation_transaction`: name the organization that the invitation is for."""
    await session.execute(_ENTER, {"organization_id": str(organization_id)})


async def enter_as_agent(
    session: AsyncSession, holder: Select[*tuple[Any, ...]]
) -> tuple[Row[*tuple[Any, ...]], frozenset[Permission]] | None:
    """Inside `credential_transaction`: name the agent that the credential belongs to.

    `holder` finds the credential by its ID, with its `principal_id` and `organization_id`.
    Returns what it found and what both may do, or None if they or the organization are not active.
    """
    found = await _enter(session, holder, func.iam_current_agent_permissions(type_=ARRAY(Text)))
    permissions = None if found is None else _parse(found.current)
    return None if found is None or permissions is None else (found, permissions)


async def enter_as_human(
    session: AsyncSession, holder: Select[*tuple[Any, ...]]
) -> tuple[Row[*tuple[Any, ...]], Role | None] | None:
    """Inside `credential_transaction` or `human_credential_transaction`: name the human.

    `holder` finds at most one session or credential, with a `principal_id` and `organization_id`.
    Returns what it found and the human's role, which is None if they may not enter, for example
    with an expired credential.
    """
    found = await _enter(session, holder, func.iam_current_role(type_=String))
    if found is None:
        return None
    return found, None if found.current is None else Role(found.current)


async def enter_as_owner(
    session: AsyncSession, principal_id: PrincipalId, organization_id: OrganizationId
) -> Role | None:
    """Inside `provisioning_transaction`: name the human, and return their role if they have one."""
    role = await session.scalar(_ENTER_AS_HUMAN, _name(principal_id, organization_id))
    return None if role is None else Role(role)


async def find_role(
    session: AsyncSession, principal_id: PrincipalId, organization_id: OrganizationId
) -> Role | None:
    """The principal's role, unless it, its membership or the organization is not active."""
    async with _transaction(
        session, principal_id=str(principal_id), organization_id=str(organization_id)
    ) as current:
        return None if current.role is None else Role(current.role)


@asynccontextmanager
async def creation_transaction(
    session: AsyncSession, principal_id: PrincipalId
) -> AsyncGenerator[OrganizationId]:
    """Yields the ID of a new organization, the only one that the principal can create in it."""
    organization_id = OrganizationId(uuid7())
    async with _transaction(
        session, principal_id=str(principal_id), organization_id=str(organization_id)
    ):
        yield organization_id


@asynccontextmanager
async def _transaction(session: AsyncSession, **context: str) -> AsyncGenerator[Row[Any]]:
    """Yield what the principal may currently do in the organization: `role` or `permissions`."""
    async with session.begin():
        # An object loaded for another organization must not answer for this one.
        session.expunge_all()
        current = (await session.execute(_BEGIN, _NO_CONTEXT | context)).one()
        if not current.is_restricted:
            raise UnsafeDatabaseRoleError
        yield current


async def _enter(
    session: AsyncSession, holder: Select[*tuple[Any, ...]], allowed: ColumnElement[Any]
) -> Row[*tuple[Any, ...]] | None:
    """Run `holder`, name whom it found, and only then look up what they may do: `current`.

    MATERIALIZED keeps this order within one statement, which saves a round trip.
    """
    found = holder.cte("found").prefix_with("MATERIALIZED")
    context = (
        select(
            func.set_config("navis.principal_id", cast(found.c.principal_id, Text), true()),
            func.set_config("navis.organization_id", cast(found.c.organization_id, Text), true()),
        )
        .cte("context")
        .prefix_with("MATERIALIZED")
    )
    query = select(found, allowed.label("current")).join_from(found, context, true())
    return (await session.execute(query)).one_or_none()


async def _check_again(session: AsyncSession, access: AccessContext) -> None:
    """In a new statement, which sees what the previous holder of the lock changed."""
    if await session.scalar(select(func.iam_current_role(type_=String))) != access.role:
        raise OrganizationAccessDeniedError


def _name(principal_id: PrincipalId, organization_id: OrganizationId) -> dict[str, str]:
    return {"principal_id": str(principal_id), "organization_id": str(organization_id)}


def _parse(permissions: list[str] | None) -> frozenset[Permission] | None:
    return None if permissions is None else frozenset(map(Permission, permissions))
