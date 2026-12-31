"""IAM tables. Only this module may query them."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from navis.iam.access import OrganizationId, PrincipalId, Role
from navis.platform.database import Base


class PrincipalKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"


class PrincipalStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class OrganizationKind(StrEnum):
    PERSONAL = "personal"
    SHARED = "shared"


class OrganizationStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class MembershipStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    REMOVED = "removed"  # final, and kept so that the member's work still has a name


class AgentStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class SecurityAction(StrEnum):
    ORGANIZATION_CREATED = "organization.created"
    ORGANIZATION_UPDATED = "organization.updated"
    MEMBERSHIP_CREATED = "membership.created"
    MEMBERSHIP_UPDATED = "membership.updated"
    OWNERSHIP_TRANSFERRED = "ownership.transferred"
    INVITATION_CREATED = "invitation.created"
    INVITATION_ACCEPTED = "invitation.accepted"
    INVITATION_REVOKED = "invitation.revoked"
    AGENT_REGISTERED = "agent.registered"
    AGENT_UPDATED = "agent.updated"
    CREDENTIAL_ISSUED = "credential.issued"
    CREDENTIAL_REVOKED = "credential.revoked"
    HUMAN_CREDENTIAL_ISSUED = "human_credential.issued"
    HUMAN_CREDENTIAL_REVOKED = "human_credential.revoked"


_GRANTABLE = "permissions <@ ARRAY['organization:read', 'members:read']::text[]"


def _stored_values(values: type[StrEnum]) -> list[str]:
    return [member.value for member in values]


def _checked(values: type[StrEnum], constraint: str, length: int = 16) -> Enum:
    return Enum(
        values,
        name=constraint,
        native_enum=False,
        create_constraint=True,
        length=length,
        values_callable=_stored_values,
    )


class Principal(Base):
    """Anyone who can act. Its ID never changes, unlike names, emails and login providers."""

    __tablename__ = "principals"
    __table_args__ = (UniqueConstraint("id", "kind"),)

    id: Mapped[PrincipalId] = mapped_column(Uuid, primary_key=True, server_default=func.uuidv7())
    kind: Mapped[PrincipalKind] = mapped_column(_checked(PrincipalKind, "kind"))
    status: Mapped[PrincipalStatus] = mapped_column(_checked(PrincipalStatus, "status"))
    # A trigger raises it when the status changes, which ends all earlier sessions for good.
    session_epoch: Mapped[int] = mapped_column(server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class HumanIdentity(Base):
    __tablename__ = "human_identities"
    __table_args__ = (
        # Together, these two guarantee that the principal is not an agent.
        ForeignKeyConstraint(["principal_id", "kind"], ["principals.id", "principals.kind"]),
        CheckConstraint("kind = 'human'", name="kind"),
    )

    principal_id: Mapped[PrincipalId] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    display_name: Mapped[str] = mapped_column(String(200))


class Organization(Base):
    """A personal or shared workspace. Both follow the same rules."""

    __tablename__ = "organizations"
    __table_args__ = (CheckConstraint(r"name ~ '\S'", name="name"),)

    id: Mapped[OrganizationId] = mapped_column(Uuid, primary_key=True, server_default=func.uuidv7())
    kind: Mapped[OrganizationKind] = mapped_column(_checked(OrganizationKind, "kind"))
    name: Mapped[str] = mapped_column(String(200))
    # Changed only by an operator. Nobody can enter a suspended organization.
    status: Mapped[OrganizationStatus] = mapped_column(
        _checked(OrganizationStatus, "status"), server_default=OrganizationStatus.ACTIVE
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (Index(None, "principal_id", "organization_id"),)

    organization_id: Mapped[OrganizationId] = mapped_column(
        Uuid, ForeignKey(Organization.id), primary_key=True
    )
    # Humans only. An agent belongs to exactly one organization instead.
    principal_id: Mapped[PrincipalId] = mapped_column(
        Uuid, ForeignKey(HumanIdentity.principal_id), primary_key=True
    )
    role: Mapped[Role] = mapped_column(_checked(Role, "role"))
    status: Mapped[MembershipStatus] = mapped_column(_checked(MembershipStatus, "status"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # As in `Principal`: a change of status ends the member's credentials for good.
    session_epoch: Mapped[int] = mapped_column(server_default=text("0"))


class Invitation(Base):
    """An offer of membership. Deleted when it is accepted or revoked."""

    __tablename__ = "invitations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "invited_by"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        CheckConstraint("num_nonnulls(email, recipient_id) = 1", name="one_recipient"),
        CheckConstraint("role <> 'owner'", name="not_owner"),
        UniqueConstraint("organization_id", "email"),
        UniqueConstraint("organization_id", "recipient_id"),
        Index(None, "organization_id", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.uuidv7())
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid)
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)  # of the token
    email: Mapped[str | None] = mapped_column(String(254))
    # No foreign key: an error would tell the inviter whether this human exists.
    recipient_id: Mapped[PrincipalId | None] = mapped_column(Uuid)
    role: Mapped[Role] = mapped_column(_checked(Role, "role"))
    invited_by: Mapped[PrincipalId] = mapped_column(Uuid)
    expires_at: Mapped[datetime]


class ExternalIdentity(Base):
    """A human at a login provider. Never matched by email, which can change hands."""

    __tablename__ = "external_identities"

    issuer: Mapped[str] = mapped_column(String(512), primary_key=True)
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    # Unique, so nothing can attach a second login to an existing human.
    principal_id: Mapped[PrincipalId] = mapped_column(
        Uuid, ForeignKey(HumanIdentity.principal_id), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LoginAttempt(Base):
    """A login that has been sent to the provider. Deleted when it returns."""

    __tablename__ = "login_attempts"

    digest: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)  # of the state
    browser_digest: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(index=True)


class BrowserSession(Base):
    """A human who is logged in. Deleted on logout."""

    __tablename__ = "browser_sessions"
    __table_args__ = (CheckConstraint("expires_at <= absolute_expires_at", name="expiry"),)

    digest: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)  # of the token
    principal_id: Mapped[PrincipalId] = mapped_column(Uuid, ForeignKey(HumanIdentity.principal_id))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(index=True)  # moves while the session is used
    absolute_expires_at: Mapped[datetime]
    principal_epoch: Mapped[int]  # the principal's session_epoch at login
    # Of the address that the provider had verified at login. Never used to find a human.
    verified_email_digest: Mapped[bytes | None] = mapped_column(LargeBinary)


class Agent(Base):
    """A machine that an organization owns. It stays when the humans named here leave."""

    __tablename__ = "agents"
    __table_args__ = (
        # Together, these two guarantee that the principal is not a human.
        ForeignKeyConstraint(["principal_id", "kind"], ["principals.id", "principals.kind"]),
        CheckConstraint("kind = 'agent'", name="kind"),
        ForeignKeyConstraint(
            ["organization_id", "sponsor_id"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        ForeignKeyConstraint(
            ["organization_id", "created_by"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        CheckConstraint(r"name ~ '\S'", name="name"),
        CheckConstraint(_GRANTABLE, name="permissions"),
        UniqueConstraint("organization_id", "principal_id"),
    )

    principal_id: Mapped[PrincipalId] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid, ForeignKey(Organization.id))
    name: Mapped[str] = mapped_column(String(200))
    # The organization's decision. An operator disables the principal instead.
    status: Mapped[AgentStatus] = mapped_column(
        _checked(AgentStatus, "status"), server_default=AgentStatus.ACTIVE
    )
    permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    sponsor_id: Mapped[PrincipalId] = mapped_column(Uuid)  # the human responsible for it now
    created_by: Mapped[PrincipalId] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AgentCredential(Base):
    """Never deleted, so that events and issuers can be traced."""

    __tablename__ = "agent_credentials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "agent_id"], ["agents.organization_id", "agents.principal_id"]
        ),
        ForeignKeyConstraint(
            ["organization_id", "issued_by"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        ForeignKeyConstraint(
            ["organization_id", "revoked_by"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        CheckConstraint(_GRANTABLE, name="permissions"),
        CheckConstraint("(revoked_at IS NULL) = (revoked_by IS NULL)", name="revocation"),
        Index(None, "agent_id", "id"),
        Index(None, "organization_id", "issued_by", postgresql_where=text("revoked_at IS NULL")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)  # public, and part of the token
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid)
    agent_id: Mapped[PrincipalId] = mapped_column(Uuid)
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)  # of the token
    # A ceiling. The agent's own permissions limit it further at every request.
    permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    issued_by: Mapped[PrincipalId] = mapped_column(Uuid)
    issuer_epoch: Mapped[int]  # the issuer's session_epoch at that time
    issued_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    revoked_by: Mapped[PrincipalId | None] = mapped_column(Uuid)


class HumanCredential(Base):
    """Lets a human use one organization without a browser. Never deleted, only revoked."""

    __tablename__ = "human_credentials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "principal_id"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
        Index(None, "principal_id", "organization_id", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)  # public, and part of the token
    principal_id: Mapped[PrincipalId] = mapped_column(Uuid)
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid)
    digest: Mapped[bytes] = mapped_column(LargeBinary, unique=True)  # of the token
    # A ceiling. The member's role limits it further at every request.
    permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    principal_epoch: Mapped[int]  # both as they were at that time
    membership_epoch: Mapped[int]
    issued_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]


class Deployment(Base):
    """At most one row: the owner and organization that an operator created without a login."""

    __tablename__ = "deployment"
    __table_args__ = (
        CheckConstraint("id = 1", name="only_one"),
        ForeignKeyConstraint(
            ["organization_id", "principal_id"],
            ["memberships.organization_id", "memberships.principal_id"],
        ),
    )

    id: Mapped[int] = mapped_column(
        SmallInteger, primary_key=True, autoincrement=False, server_default=text("1")
    )
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid)
    principal_id: Mapped[PrincipalId] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SecurityEvent(Base):
    """Who changed what in an organization. Requests can add events, not read or change them."""

    __tablename__ = "security_events"
    __table_args__ = (Index(None, "organization_id", "id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.uuidv7())
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now())
    organization_id: Mapped[OrganizationId] = mapped_column(Uuid, ForeignKey(Organization.id))
    actor_id: Mapped[PrincipalId] = mapped_column(Uuid, ForeignKey(Principal.id))
    action: Mapped[SecurityAction] = mapped_column(_checked(SecurityAction, "action", length=32))
    target_id: Mapped[PrincipalId | None] = mapped_column(Uuid, ForeignKey(Principal.id))
    changes: Mapped[dict[str, dict[str, str | None]]] = mapped_column(JSONB)
    invitation_id: Mapped[UUID | None]  # no foreign key, because invitations are deleted
    credential_id: Mapped[UUID | None] = mapped_column(ForeignKey(AgentCredential.id))
    request_id: Mapped[UUID | None]  # as in the logs and the response
    human_credential_id: Mapped[UUID | None] = mapped_column(ForeignKey(HumanCredential.id))
    # The database fills these in: the human credential that the actor presented, and the login of
    # an operator who acted in their name.
    authenticated_by: Mapped[UUID | None] = mapped_column(
        ForeignKey(HumanCredential.id), server_default=text("iam_current_human_credential_id()")
    )
    operator_login: Mapped[str | None] = mapped_column(
        String(63), server_default=text("iam_current_operator()")
    )
