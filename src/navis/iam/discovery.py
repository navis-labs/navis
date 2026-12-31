"""What a principal may learn before choosing an organization."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, OrganizationId, PrincipalId, Role
from navis.iam.errors import OrganizationAccessDeniedError
from navis.iam.models import (
    HumanIdentity,
    Membership,
    MembershipStatus,
    Organization,
    OrganizationKind,
    OrganizationStatus,
    Principal,
    PrincipalStatus,
)
from navis.iam.transactions import find_role, identity_transaction


@dataclass(frozen=True, slots=True)
class OrganizationMembership:
    organization_id: OrganizationId
    name: str
    kind: OrganizationKind
    role: Role


@dataclass(frozen=True, slots=True)
class HumanProfile:
    id: PrincipalId
    display_name: str


async def get_profile(session: AsyncSession, principal_id: PrincipalId) -> HumanProfile:
    query = select(HumanIdentity.display_name).where(HumanIdentity.principal_id == principal_id)
    async with identity_transaction(session, principal_id):
        name = (await session.scalars(query)).one()
    return HumanProfile(principal_id, name)


async def list_memberships(
    session: AsyncSession,
    principal_id: PrincipalId,
    *,
    limit: int,
    after: OrganizationId | None = None,
    only: OrganizationId | None = None,
) -> list[OrganizationMembership]:
    """One page of what this principal can enter now. For the next, pass the last organization."""
    query = (
        select(Organization.id, Organization.name, Organization.kind, Membership.role)
        .join(Membership, Membership.organization_id == Organization.id)
        .join(Principal, Principal.id == Membership.principal_id)
        .where(
            Membership.principal_id == principal_id,
            Membership.status == MembershipStatus.ACTIVE,
            Principal.status == PrincipalStatus.ACTIVE,
            Organization.status == OrganizationStatus.ACTIVE,
        )
        .order_by(Membership.organization_id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(Membership.organization_id > after)
    if only is not None:
        query = query.where(Membership.organization_id == only)
    async with identity_transaction(session, principal_id):
        rows = (await session.execute(query)).all()
    return [
        OrganizationMembership(organization_id=row.id, name=row.name, kind=row.kind, role=row.role)
        for row in rows
    ]


async def authorize(
    session: AsyncSession, principal_id: PrincipalId, organization_id: OrganizationId
) -> AccessContext:
    """Turn a requested organization into verified access, or refuse.

    The organization may come from the client. The principal must come from authentication.
    """
    role = await find_role(session, principal_id, organization_id)
    if role is None:
        raise OrganizationAccessDeniedError
    return AccessContext(principal_id, organization_id, role)
