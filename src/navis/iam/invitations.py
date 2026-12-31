"""How a human joins an organization that already exists."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hmac import compare_digest
from secrets import token_urlsafe
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from navis.iam.access import AccessContext, OrganizationId, Permission, PrincipalId, Role
from navis.iam.audit import record_event
from navis.iam.discovery import OrganizationMembership
from navis.iam.errors import (
    AlreadyInvitedError,
    AlreadyMemberError,
    InvalidInvitationError,
    InvitationNotFoundError,
    MembershipRemovedError,
    OrganizationAccessDeniedError,
    PermissionDeniedError,
    VerifiedEmailRequiredError,
    WrongRecipientError,
)
from navis.iam.models import (
    Invitation,
    Membership,
    MembershipStatus,
    Organization,
    Principal,
    PrincipalStatus,
    SecurityAction,
)
from navis.iam.sessions import ActiveSession
from navis.iam.transactions import (
    digest,
    enter_organization,
    exclusive_transaction,
    invitation_transaction,
    tenant_transaction,
)


@dataclass(frozen=True, slots=True)
class InvitationDetails:
    """For exactly one recipient: an email address or a principal."""

    id: UUID
    email: str | None
    recipient_id: PrincipalId | None
    role: Role
    invited_by: PrincipalId
    expires_at: datetime


async def create_invitation(
    session: AsyncSession,
    access: AccessContext,
    *,
    role: Role,
    lifetime: timedelta,
    email: str | None = None,
    recipient_id: PrincipalId | None = None,
) -> tuple[InvitationDetails, str]:
    """Return the invitation and its token, which cannot be read again.

    `email` must be normalized.
    """
    access.require(Permission.MANAGE_MEMBERS)
    if role is Role.OWNER:  # owners are appointed among members
        raise PermissionDeniedError
    token = token_urlsafe(32)
    async with exclusive_transaction(session, access):
        if recipient_id is not None:
            status = await _membership_status(session, access.organization_id, recipient_id)
            if status is not None:
                raise _cannot_join(status)
        await session.execute(
            delete(Invitation)
            .where(
                Invitation.organization_id == access.organization_id,
                Invitation.expires_at <= func.now(),
            )
            .execution_options(synchronize_session=False)
        )
        created = (
            await session.execute(
                insert(Invitation)
                .values(
                    organization_id=access.organization_id,
                    digest=digest(token),
                    email=email,
                    recipient_id=recipient_id,
                    role=role,
                    invited_by=access.principal_id,
                    expires_at=func.now() + lifetime,
                )
                .on_conflict_do_nothing()
                .returning(Invitation.id, Invitation.expires_at)
            )
        ).one_or_none()
        if created is None:
            raise AlreadyInvitedError
        await record_event(
            session,
            SecurityAction.INVITATION_CREATED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            invitation_id=created.id,
            changes={"role": (None, role)},
        )
    details = InvitationDetails(
        id=created.id,
        email=email,
        recipient_id=recipient_id,
        role=role,
        invited_by=access.principal_id,
        expires_at=created.expires_at,
    )
    return details, token


async def list_invitations(
    session: AsyncSession, access: AccessContext, *, limit: int, after: UUID | None = None
) -> list[InvitationDetails]:
    """One page of those that can still be accepted. For the next one, pass the last ID."""
    access.require(Permission.MANAGE_MEMBERS)
    query = (
        select(
            Invitation.id,
            Invitation.email,
            Invitation.recipient_id,
            Invitation.role,
            Invitation.invited_by,
            Invitation.expires_at,
        )
        .where(
            Invitation.organization_id == access.organization_id,
            Invitation.expires_at > func.now(),
        )
        .order_by(Invitation.id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(Invitation.id > after)
    async with tenant_transaction(session, access):
        rows = (await session.execute(query)).all()
    return [
        InvitationDetails(
            id=row.id,
            email=row.email,
            recipient_id=row.recipient_id,
            role=row.role,
            invited_by=row.invited_by,
            expires_at=row.expires_at,
        )
        for row in rows
    ]


async def revoke_invitation(
    session: AsyncSession, access: AccessContext, invitation_id: UUID
) -> None:
    access.require(Permission.MANAGE_MEMBERS)
    async with exclusive_transaction(session, access):
        if not await _delete(session, access.organization_id, invitation_id):
            raise InvitationNotFoundError
        await record_event(
            session,
            SecurityAction.INVITATION_REVOKED,
            organization_id=access.organization_id,
            actor_id=access.principal_id,
            invitation_id=invitation_id,
        )


async def accept_invitation(
    session: AsyncSession, human: ActiveSession, token: str
) -> OrganizationMembership:
    """Join the organization and use up the invitation, or change nothing."""
    principal_id = human.principal_id
    async with invitation_transaction(session, principal_id, token):
        # Locked, so that it is used once and not revoked in the meantime.
        invitation = (
            await session.execute(
                select(
                    Invitation.id,
                    Invitation.organization_id,
                    Invitation.email,
                    Invitation.recipient_id,
                    Invitation.role,
                    Invitation.invited_by,
                )
                .where(Invitation.digest == digest(token), Invitation.expires_at > func.now())
                .with_for_update()
            )
        ).one_or_none()
        if invitation is None:
            raise InvalidInvitationError
        _check_recipient(human, invitation.email, invitation.recipient_id)

        organization_id = invitation.organization_id
        await enter_organization(session, organization_id)
        joined = await session.scalar(
            insert(Membership)
            .values(
                organization_id=organization_id,
                principal_id=principal_id,
                role=invitation.role,
                status=MembershipStatus.ACTIVE,
            )
            .on_conflict_do_nothing()
            .returning(Membership.principal_id)
        )
        if joined is None:
            status = await _membership_status(session, organization_id, principal_id)
            raise _cannot_join(status)

        # Visible only now, and only if the organization is active.
        inviter_role = (
            select(Membership.role)
            .join(Principal, Principal.id == Membership.principal_id)
            .where(
                Membership.organization_id == organization_id,
                Membership.principal_id == invitation.invited_by,
                Membership.status == MembershipStatus.ACTIVE,
                Principal.status == PrincipalStatus.ACTIVE,
            )
            .scalar_subquery()
        )
        organization = (
            await session.execute(
                select(
                    Organization.name, Organization.kind, inviter_role.label("inviter_role")
                ).where(Organization.id == organization_id)
            )
        ).one_or_none()
        if organization is None:
            raise OrganizationAccessDeniedError
        # Otherwise an admin who was removed could return through an invitation of their own.
        if organization.inviter_role is None or not AccessContext(
            invitation.invited_by, organization_id, organization.inviter_role
        ).allows(Permission.MANAGE_MEMBERS):
            raise InvalidInvitationError

        for action in (SecurityAction.INVITATION_ACCEPTED, SecurityAction.MEMBERSHIP_CREATED):
            await record_event(
                session,
                action,
                organization_id=organization_id,
                actor_id=principal_id,
                target_id=principal_id,
                invitation_id=invitation.id,
                changes={"role": (None, invitation.role)},
            )
        # Last, because the database admits a member only while the invitation exists.
        if not await _delete(session, organization_id, invitation.id):
            raise InvalidInvitationError
    return OrganizationMembership(
        organization_id, organization.name, organization.kind, invitation.role
    )


def _check_recipient(
    human: ActiveSession, email: str | None, recipient_id: PrincipalId | None
) -> None:
    if email is None:
        if recipient_id != human.principal_id:
            raise WrongRecipientError
    elif human.verified_email_digest is None:
        raise VerifiedEmailRequiredError
    elif not compare_digest(human.verified_email_digest, digest(email)):
        raise WrongRecipientError


async def _membership_status(
    session: AsyncSession, organization_id: OrganizationId, principal_id: PrincipalId
) -> MembershipStatus | None:
    return await session.scalar(
        select(Membership.status).where(
            Membership.organization_id == organization_id, Membership.principal_id == principal_id
        )
    )


def _cannot_join(status: MembershipStatus | None) -> AlreadyMemberError | MembershipRemovedError:
    if status is MembershipStatus.REMOVED:
        return MembershipRemovedError()
    return AlreadyMemberError()


async def _delete(
    session: AsyncSession, organization_id: OrganizationId, invitation_id: UUID
) -> bool:
    deleted = await session.scalar(
        delete(Invitation)
        .where(Invitation.organization_id == organization_id, Invitation.id == invitation_id)
        .returning(Invitation.id)
        .execution_options(synchronize_session=False)
    )
    return deleted is not None
