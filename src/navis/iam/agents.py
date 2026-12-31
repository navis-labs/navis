"""Agents: machine principals that belong to one organization, with permissions of their own."""

from collections.abc import Set
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import uuid7

from sqlalchemy import Row, exists, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, AgentAccess, Permission, PrincipalId
from navis.iam.audit import record_event
from navis.iam.credentials import revoke_credentials
from navis.iam.errors import (
    AgentNotFoundError,
    OrganizationAccessDeniedError,
    SponsorNotEligibleError,
)
from navis.iam.models import (
    Agent,
    AgentCredential,
    AgentStatus,
    Membership,
    MembershipStatus,
    Principal,
    PrincipalKind,
    PrincipalStatus,
    SecurityAction,
)
from navis.iam.transactions import exclusive_transaction, tenant_transaction

_DETAILS = (
    Agent.principal_id,
    Agent.name,
    Agent.status,
    Agent.permissions,
    Agent.sponsor_id,
    Agent.created_by,
    Agent.created_at,
)


@dataclass(frozen=True, slots=True)
class AgentDetails:
    id: PrincipalId
    name: str
    status: AgentStatus
    permissions: frozenset[Permission]
    sponsor_id: PrincipalId  # the human responsible for it now
    created_by: PrincipalId
    created_at: datetime


async def register_agent(
    session: AsyncSession, access: AccessContext, *, name: str, permissions: Set[Permission]
) -> AgentDetails:
    """Create an agent of the organization. The caller becomes its sponsor."""
    access.require(Permission.MANAGE_AGENTS)
    agent_id = PrincipalId(uuid7())
    async with exclusive_transaction(session, access):
        await session.execute(
            insert(Principal).values(
                id=agent_id, kind=PrincipalKind.AGENT, status=PrincipalStatus.ACTIVE
            )
        )
        created = await session.execute(
            insert(Agent)
            .values(
                principal_id=agent_id,
                kind="agent",
                organization_id=access.organization_id,
                name=name,
                permissions=sorted(permissions),
                sponsor_id=access.principal_id,
                created_by=access.principal_id,
            )
            .returning(*_DETAILS)
        )
        agent = _describe(created.one())
        await record_event(
            session,
            SecurityAction.AGENT_REGISTERED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            target_id=agent_id,
            changes={"name": (None, name), "permissions": (None, _render(permissions))},
        )
    return agent


async def list_agents(
    session: AsyncSession, access: AccessContext, *, limit: int, after: PrincipalId | None = None
) -> list[AgentDetails]:
    """One page, including suspended agents. For the next one, pass the last ID."""
    access.require(Permission.READ_AGENTS)
    query = (
        select(*_DETAILS)
        .where(Agent.organization_id == access.organization_id)
        .order_by(Agent.principal_id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(Agent.principal_id > after)
    async with tenant_transaction(session, access):
        rows = (await session.execute(query)).all()
    return [_describe(row) for row in rows]


async def get_agent(
    session: AsyncSession, access: AccessContext, agent_id: PrincipalId
) -> AgentDetails:
    access.require(Permission.READ_AGENTS)
    async with tenant_transaction(session, access):
        return await _find(session, access, agent_id)


async def update_agent(
    session: AsyncSession,
    access: AccessContext,
    agent_id: PrincipalId,
    *,
    name: str | None = None,
    status: AgentStatus | None = None,
    permissions: Set[Permission] | None = None,
    sponsor_id: PrincipalId | None = None,
) -> AgentDetails:
    """Change what is given. Suspending an agent revokes its credentials for good."""
    access.require(Permission.MANAGE_AGENTS)
    async with exclusive_transaction(session, access):
        old = await _find(session, access, agent_id)
        new = replace(
            old,
            name=old.name if name is None else name,
            status=status or old.status,
            permissions=old.permissions if permissions is None else frozenset(permissions),
            sponsor_id=sponsor_id or old.sponsor_id,
        )
        if new.sponsor_id != old.sponsor_id and not await _can_sponsor(
            session, access, new.sponsor_id
        ):
            raise SponsorNotEligibleError
        before, after = _changeable(old), _changeable(new)
        if before == after:
            return old
        await record_event(
            session,
            SecurityAction.AGENT_UPDATED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            target_id=agent_id,
            changes={
                field: (value, after[field])
                for field, value in before.items()
                if value != after[field]
            },
        )
        if new.status is AgentStatus.SUSPENDED:
            await revoke_credentials(session, access, AgentCredential.agent_id == agent_id)
        changed = await session.scalar(
            update(Agent)
            .where(Agent.organization_id == access.organization_id, Agent.principal_id == agent_id)
            .values(
                name=new.name,
                status=new.status,
                permissions=sorted(new.permissions),
                sponsor_id=new.sponsor_id,
            )
            .returning(Agent.principal_id)
            .execution_options(synchronize_session=False)
        )
        if changed is None:  # refused by the database
            raise OrganizationAccessDeniedError
    return new


async def get_agent_name(session: AsyncSession, access: AgentAccess) -> str:
    """An agent may always know its own name."""
    query = select(Agent.name).where(Agent.principal_id == access.principal_id)
    async with tenant_transaction(session, access):
        return (await session.scalars(query)).one()


async def _find(
    session: AsyncSession, access: AccessContext, agent_id: PrincipalId
) -> AgentDetails:
    query = select(*_DETAILS).where(
        Agent.organization_id == access.organization_id, Agent.principal_id == agent_id
    )
    row = (await session.execute(query)).one_or_none()
    if row is None:
        raise AgentNotFoundError
    return _describe(row)


def _describe(
    row: Row[PrincipalId, str, AgentStatus, list[str], PrincipalId, PrincipalId, datetime],
) -> AgentDetails:
    return AgentDetails(
        id=row.principal_id,
        name=row.name,
        status=row.status,
        permissions=frozenset(map(Permission, row.permissions)),
        sponsor_id=row.sponsor_id,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _changeable(agent: AgentDetails) -> dict[str, str]:
    return {
        "name": agent.name,
        "status": agent.status,
        "permissions": _render(agent.permissions),
        "sponsor_id": str(agent.sponsor_id),
    }


def _render(permissions: Set[Permission]) -> str:
    return " ".join(sorted(permissions))


async def _can_sponsor(
    session: AsyncSession, access: AccessContext, principal_id: PrincipalId
) -> bool:
    active_member = exists().where(
        Membership.organization_id == access.organization_id,
        Membership.principal_id == principal_id,
        Membership.status == MembershipStatus.ACTIVE,
        Principal.id == Membership.principal_id,
        Principal.status == PrincipalStatus.ACTIVE,
    )
    return bool(await session.scalar(select(active_member)))
