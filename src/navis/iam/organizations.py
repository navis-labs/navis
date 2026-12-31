"""Creating an organization, and operations inside one."""

from dataclasses import dataclass

from sqlalchemy import Row, case, exists, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import (
    Access,
    AccessContext,
    CreationPolicy,
    OrganizationId,
    Permission,
    PrincipalId,
    Role,
)
from navis.iam.audit import record_event
from navis.iam.credentials import revoke_credentials
from navis.iam.discovery import OrganizationMembership
from navis.iam.errors import (
    AuthenticationRequiredError,
    LastOwnerError,
    MemberNotEligibleError,
    MemberNotFoundError,
    OrganizationAccessDeniedError,
)
from navis.iam.models import (
    AgentCredential,
    HumanIdentity,
    Membership,
    MembershipStatus,
    Organization,
    OrganizationKind,
    Principal,
    PrincipalStatus,
    SecurityAction,
)
from navis.iam.transactions import creation_transaction, exclusive_transaction, tenant_transaction


@dataclass(frozen=True, slots=True)
class OrganizationDetails:
    id: OrganizationId
    name: str
    kind: OrganizationKind


@dataclass(frozen=True, slots=True)
class MemberDetails:
    principal_id: PrincipalId
    display_name: str
    role: Role
    status: MembershipStatus


async def create_organization(
    session: AsyncSession,
    principal_id: PrincipalId,
    policy: CreationPolicy,
    *,
    kind: OrganizationKind,
    name: str,
) -> OrganizationMembership:
    """Create an organization with this human as its owner."""
    policy.require(principal_id)
    status = select(Principal.status).where(Principal.id == principal_id)
    async with creation_transaction(session, principal_id) as organization_id:
        if await session.scalar(status) is not PrincipalStatus.ACTIVE:
            raise AuthenticationRequiredError
        await insert_organization(session, organization_id, principal_id, kind=kind, name=name)
    return OrganizationMembership(organization_id, name, kind, Role.OWNER)


async def insert_organization(
    session: AsyncSession,
    organization_id: OrganizationId,
    owner_id: PrincipalId,
    *,
    kind: OrganizationKind,
    name: str,
) -> None:
    """In a transaction whose context names both."""
    await session.execute(insert(Organization).values(id=organization_id, kind=kind, name=name))
    await session.execute(
        insert(Membership).values(
            organization_id=organization_id,
            principal_id=owner_id,
            role=Role.OWNER,
            status=MembershipStatus.ACTIVE,
        )
    )
    await record_event(
        session,
        SecurityAction.ORGANIZATION_CREATED,
        organization_id=organization_id,
        actor_id=owner_id,
        changes={},
    )


async def get_organization(session: AsyncSession, access: Access) -> OrganizationDetails:
    access.require(Permission.READ_ORGANIZATION)
    query = select(Organization.id, Organization.name, Organization.kind).where(
        Organization.id == access.organization_id
    )
    async with tenant_transaction(session, access):
        row = (await session.execute(query)).one_or_none()
    if row is None:  # suspended a moment ago
        raise OrganizationAccessDeniedError
    return OrganizationDetails(id=row.id, name=row.name, kind=row.kind)


async def rename_organization(
    session: AsyncSession, access: AccessContext, name: str
) -> OrganizationDetails:
    access.require(Permission.UPDATE_ORGANIZATION)
    is_current = Organization.id == access.organization_id
    async with exclusive_transaction(session, access):
        current = (
            await session.execute(select(Organization.name, Organization.kind).where(is_current))
        ).one()
        if name != current.name:
            await record_event(
                session,
                SecurityAction.ORGANIZATION_UPDATED,
                organization_id=access.organization_id,
                actor_id=access.principal_id,
                changes={"name": (current.name, name)},
            )
            changed = await session.scalar(
                update(Organization)
                .where(is_current)
                .values(name=name)
                .returning(Organization.id)
                .execution_options(synchronize_session=False)
            )
            if changed is None:  # refused by the database
                raise OrganizationAccessDeniedError
    return OrganizationDetails(access.organization_id, name, current.kind)


async def list_members(
    session: AsyncSession, access: Access, *, limit: int, after: PrincipalId | None = None
) -> list[MemberDetails]:
    """One page, without removed members. For the next one, pass the last principal ID."""
    access.require(Permission.READ_MEMBERS)
    members = (
        select(Membership.principal_id, Membership.role, Membership.status)
        .where(
            Membership.organization_id == access.organization_id,
            Membership.status != MembershipStatus.REMOVED,
        )
        .order_by(Membership.principal_id)
        .limit(limit)
    )
    if after is not None:
        members = members.where(Membership.principal_id > after)
    # Names are looked up for this page only. PostgreSQL expects few members, because of the
    # policies, and would otherwise look up everyone in a large organization before the limit.
    page = members.subquery()
    query = (
        select(page, HumanIdentity.display_name)
        .join(HumanIdentity, HumanIdentity.principal_id == page.c.principal_id)
        .order_by(page.c.principal_id)
    )
    async with tenant_transaction(session, access):
        rows = (await session.execute(query)).all()
    return [
        MemberDetails(
            principal_id=row.principal_id,
            display_name=row.display_name,
            role=row.role,
            status=row.status,
        )
        for row in rows
    ]


async def update_membership(
    session: AsyncSession,
    access: AccessContext,
    principal_id: PrincipalId,
    *,
    role: Role | None = None,
    status: MembershipStatus | None = None,
) -> MemberDetails:
    """Change a member's role, status or both. Only owners may change owners or appoint them.

    Suspending or removing a member revokes the agent credentials that they issued.
    """
    access.require(Permission.MANAGE_MEMBERS)
    is_member = (
        Membership.organization_id == access.organization_id,
        Membership.principal_id == principal_id,
        Membership.status != MembershipStatus.REMOVED,
    )
    async with exclusive_transaction(session, access):
        current = await _find_member(session, access, principal_id)
        new_role, new_status = role or current.role, status or current.status
        if Role.OWNER in {current.role, new_role}:
            access.require(Permission.MANAGE_OWNERS)
        becomes_owner = new_role is Role.OWNER and current.role is not Role.OWNER
        if becomes_owner and not (
            new_status is MembershipStatus.ACTIVE
            and current.principal_status is PrincipalStatus.ACTIVE
        ):
            raise MemberNotEligibleError
        loses_owner = _is_owner(current.role, current.status) and not _is_owner(
            new_role, new_status
        )
        if loses_owner and not await _has_another_owner(session, access, principal_id):
            raise LastOwnerError
        changes: dict[str, tuple[str, str]] = {}
        if new_role is not current.role:
            changes["role"] = (current.role, new_role)
        if new_status is not current.status:
            changes["status"] = (current.status, new_status)
        if changes:
            await record_event(
                session,
                SecurityAction.MEMBERSHIP_UPDATED,
                organization_id=access.organization_id,
                actor_id=access.principal_id,
                target_id=principal_id,
                changes=changes,
            )
            if new_status is not MembershipStatus.ACTIVE:
                await revoke_credentials(session, access, AgentCredential.issued_by == principal_id)
            changed = await session.scalar(
                update(Membership)
                .where(*is_member)
                .values(role=new_role, status=new_status)
                .returning(Membership.principal_id)
                .execution_options(synchronize_session=False)
            )
            if changed is None:  # refused by the database
                raise OrganizationAccessDeniedError
    return MemberDetails(principal_id, current.display_name, new_role, new_status)


async def transfer_ownership(
    session: AsyncSession, access: AccessContext, principal_id: PrincipalId
) -> MemberDetails:
    """Make another member an owner in the caller's place. The caller becomes an admin."""
    access.require(Permission.MANAGE_OWNERS)
    async with exclusive_transaction(session, access):
        recipient = await _find_member(session, access, principal_id)
        if (
            principal_id == access.principal_id
            or recipient.status is not MembershipStatus.ACTIVE
            or recipient.principal_status is not PrincipalStatus.ACTIVE
        ):
            raise MemberNotEligibleError
        await record_event(
            session,
            SecurityAction.OWNERSHIP_TRANSFERRED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            target_id=principal_id,
            changes={"role": (recipient.role, Role.OWNER), "actor_role": (Role.OWNER, Role.ADMIN)},
        )
        changed = await session.scalars(
            update(Membership)
            .where(
                Membership.organization_id == access.organization_id,
                Membership.principal_id.in_((principal_id, access.principal_id)),
            )
            .values(
                role=case((Membership.principal_id == principal_id, Role.OWNER), else_=Role.ADMIN)
            )
            .returning(Membership.principal_id)
            .execution_options(synchronize_session=False)
        )
        if len(changed.all()) != 2:  # refused by the database
            raise OrganizationAccessDeniedError
    return MemberDetails(principal_id, recipient.display_name, Role.OWNER, MembershipStatus.ACTIVE)


async def _find_member(
    session: AsyncSession, access: AccessContext, principal_id: PrincipalId
) -> Row[str, Role, MembershipStatus, PrincipalStatus]:
    query = (
        select(
            HumanIdentity.display_name,
            Membership.role,
            Membership.status,
            Principal.status.label("principal_status"),
        )
        .join(HumanIdentity, HumanIdentity.principal_id == Membership.principal_id)
        .join(Principal, Principal.id == Membership.principal_id)
        .where(
            Membership.organization_id == access.organization_id,
            Membership.principal_id == principal_id,
            Membership.status != MembershipStatus.REMOVED,
        )
    )
    member = (await session.execute(query)).one_or_none()
    if member is None:
        raise MemberNotFoundError
    return member


def _is_owner(role: Role, status: MembershipStatus) -> bool:
    return role is Role.OWNER and status is MembershipStatus.ACTIVE


async def _has_another_owner(
    session: AsyncSession, access: AccessContext, principal_id: PrincipalId
) -> bool:
    other_owner = exists().where(
        Membership.organization_id == access.organization_id,
        Membership.principal_id != principal_id,
        Membership.role == Role.OWNER,
        Membership.status == MembershipStatus.ACTIVE,
        Principal.id == Membership.principal_id,
        Principal.status == PrincipalStatus.ACTIVE,
    )
    return bool(await session.scalar(select(other_owner)))
