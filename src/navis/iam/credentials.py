"""Credentials of agents: opaque tokens, of which the database holds only a digest."""

from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import ColumnElement, and_, exists, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import (
    AccessContext,
    AgentAccess,
    Permission,
    PresentedCredential,
    PrincipalId,
)
from navis.iam.audit import record_event, record_revocations
from navis.iam.errors import (
    AgentNotFoundError,
    AgentSuspendedError,
    CredentialLimitError,
    CredentialNotFoundError,
    InvalidCredentialError,
    ScopeExceededError,
)
from navis.iam.models import (
    Agent,
    AgentCredential,
    AgentStatus,
    Principal,
    PrincipalStatus,
    SecurityAction,
)
from navis.iam.tokens import new_token, read_token
from navis.iam.transactions import (
    credential_transaction,
    digest,
    enter_as_agent,
    exclusive_transaction,
    tenant_transaction,
)
from navis.platform.logging import identify_caller

_ACTIVE_LIMIT = 2  # one in use, and one to replace it


@dataclass(frozen=True, slots=True)
class CredentialDetails:
    id: UUID
    permissions: frozenset[Permission]
    issued_by: PrincipalId
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: PrincipalId | None
    is_active: bool


async def authenticate_agent(session: AsyncSession, token: str) -> AgentAccess:
    """Turn a presented token into what it allows, or refuse without saying why."""
    match read_token(token):
        case ("agent", credential_id):
            pass
        case _:
            raise InvalidCredentialError
    query = select(
        AgentCredential.agent_id.label("principal_id"),
        AgentCredential.organization_id,
        AgentCredential.expires_at,
        AgentCredential.digest,
    ).where(AgentCredential.id == credential_id)
    async with credential_transaction(session, token):
        entered = await enter_as_agent(session, query)
    if entered is None:
        raise InvalidCredentialError
    found, permissions = entered
    if not compare_digest(found.digest, digest(token)):
        raise InvalidCredentialError
    presented = PresentedCredential(credential_id, permissions, found.expires_at, found.digest)
    identify_caller(found.principal_id, authenticated_by=credential_id)
    return AgentAccess(found.principal_id, found.organization_id, credential=presented)


async def issue_credential(
    session: AsyncSession,
    access: AccessContext,
    agent_id: PrincipalId,
    *,
    permissions: Set[Permission],
    lifetime: timedelta,
) -> tuple[CredentialDetails, str]:
    """Return the credential and its token, which cannot be read again."""
    access.require(Permission.MANAGE_AGENTS)
    credential_id, token = new_token("agent")
    async with exclusive_transaction(session, access):
        agent = (
            await session.execute(
                select(Agent.status, Agent.permissions).where(
                    Agent.organization_id == access.organization_id, Agent.principal_id == agent_id
                )
            )
        ).one_or_none()
        if agent is None:
            raise AgentNotFoundError
        if agent.status is not AgentStatus.ACTIVE:
            raise AgentSuspendedError
        if not permissions <= set(agent.permissions):
            raise ScopeExceededError
        active = await session.scalar(
            select(func.count()).where(AgentCredential.agent_id == agent_id, _is_active())
        )
        if active is None or active >= _ACTIVE_LIMIT:
            raise CredentialLimitError
        epoch = select(Principal.session_epoch).where(Principal.id == access.principal_id)
        issued = (
            await session.execute(
                insert(AgentCredential)
                .values(
                    id=credential_id,
                    organization_id=access.organization_id,
                    agent_id=agent_id,
                    digest=digest(token),
                    permissions=sorted(permissions),
                    issued_by=access.principal_id,
                    issuer_epoch=epoch.scalar_subquery(),
                    expires_at=func.now() + lifetime,
                )
                .returning(AgentCredential.issued_at, AgentCredential.expires_at)
            )
        ).one()
        await record_event(
            session,
            SecurityAction.CREDENTIAL_ISSUED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            target_id=agent_id,
            credential_id=credential_id,
            changes={
                "permissions": (None, " ".join(sorted(permissions))),
                "expires_at": (None, issued.expires_at.isoformat()),
            },
        )
    details = CredentialDetails(
        id=credential_id,
        permissions=frozenset(permissions),
        issued_by=access.principal_id,
        issued_at=issued.issued_at,
        expires_at=issued.expires_at,
        revoked_at=None,
        revoked_by=None,
        is_active=True,
    )
    return details, token


async def list_credentials(
    session: AsyncSession,
    access: AccessContext,
    agent_id: PrincipalId,
    *,
    limit: int,
    after: UUID | None = None,
) -> list[CredentialDetails]:
    """One page of all that were ever issued. For the next one, pass the last ID."""
    access.require(Permission.MANAGE_AGENTS)
    query = (
        select(
            AgentCredential.id,
            AgentCredential.permissions,
            AgentCredential.issued_by,
            AgentCredential.issued_at,
            AgentCredential.expires_at,
            AgentCredential.revoked_at,
            AgentCredential.revoked_by,
            _is_active().label("is_active"),
        )
        .where(
            AgentCredential.organization_id == access.organization_id,
            AgentCredential.agent_id == agent_id,
        )
        .order_by(AgentCredential.id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(AgentCredential.id > after)
    agent_exists = exists().where(
        Agent.organization_id == access.organization_id, Agent.principal_id == agent_id
    )
    async with tenant_transaction(session, access):
        rows = (await session.execute(query)).all()
        if not rows and not await session.scalar(select(agent_exists)):
            raise AgentNotFoundError
    return [
        CredentialDetails(
            id=row.id,
            permissions=frozenset(map(Permission, row.permissions)),
            issued_by=row.issued_by,
            issued_at=row.issued_at,
            expires_at=row.expires_at,
            revoked_at=row.revoked_at,
            revoked_by=row.revoked_by,
            is_active=row.is_active,
        )
        for row in rows
    ]


async def revoke_credential(
    session: AsyncSession, access: AccessContext, agent_id: PrincipalId, credential_id: UUID
) -> None:
    access.require(Permission.MANAGE_AGENTS)
    async with exclusive_transaction(session, access):
        revoked = await revoke_credentials(
            session,
            access,
            AgentCredential.agent_id == agent_id,
            AgentCredential.id == credential_id,
        )
        if not revoked:
            raise CredentialNotFoundError


async def revoke_credentials(
    session: AsyncSession, access: AccessContext, *conditions: ColumnElement[bool]
) -> bool:
    """Inside `exclusive_transaction`: revoke for good whatever matches in the organization."""
    matching = (
        AgentCredential.organization_id == access.organization_id,
        AgentCredential.revoked_at.is_(None),
        *conditions,
    )
    await record_revocations(session, AgentCredential, access.principal_id, matching)
    revoked = await session.scalars(
        update(AgentCredential)
        .where(*matching)
        .values(revoked_at=func.now(), revoked_by=access.principal_id)
        .returning(AgentCredential.id)
        .execution_options(synchronize_session=False)
    )
    return bool(revoked.all())


def _is_active() -> ColumnElement[bool]:
    """As iam_current_agent_permissions() judges the credential itself."""
    issuer_can_act = exists().where(
        Principal.id == AgentCredential.issued_by,
        Principal.status == PrincipalStatus.ACTIVE,
        Principal.session_epoch == AgentCredential.issuer_epoch,
    )
    return and_(
        AgentCredential.revoked_at.is_(None),
        AgentCredential.expires_at > func.now(),
        issuer_can_act,
    )
