"""Who may do what in an organization."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Literal, NewType
from uuid import UUID

from navis.iam.errors import OrganizationCreationDeniedError, PermissionDeniedError

PrincipalId = NewType("PrincipalId", UUID)
OrganizationId = NewType("OrganizationId", UUID)


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Permission(StrEnum):
    READ_ORGANIZATION = "organization:read"
    UPDATE_ORGANIZATION = "organization:update"
    READ_MEMBERS = "members:read"
    MANAGE_MEMBERS = "members:manage"
    MANAGE_OWNERS = "owners:manage"
    READ_AGENTS = "agents:read"
    MANAGE_AGENTS = "agents:manage"


@dataclass(frozen=True, slots=True)
class CreationPolicy:
    """Who may create organizations. The deployment decides, never the first who asks."""

    creators: Literal["everyone"] | frozenset[PrincipalId]

    def require(self, principal_id: PrincipalId) -> None:
        if self.creators != "everyone" and principal_id not in self.creators:
            raise OrganizationCreationDeniedError


# What an agent can be granted. The database refuses anything else too, so that no agent manages
# people or other agents.
type AgentPermission = Literal[Permission.READ_ORGANIZATION, Permission.READ_MEMBERS]

_MEMBER = frozenset({Permission.READ_ORGANIZATION, Permission.READ_MEMBERS, Permission.READ_AGENTS})
_ADMIN = _MEMBER | {
    Permission.UPDATE_ORGANIZATION,
    Permission.MANAGE_MEMBERS,
    Permission.MANAGE_AGENTS,
}
_OWNER = _ADMIN | {Permission.MANAGE_OWNERS}
_PERMISSIONS = {Role.OWNER: _OWNER, Role.ADMIN: _ADMIN, Role.MEMBER: _MEMBER}


@dataclass(frozen=True, slots=True)
class PresentedCredential:
    """What a human or agent sent instead of a login session."""

    id: UUID
    permissions: frozenset[Permission]  # a human's role may allow less
    expires_at: datetime
    digest: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class Access(ABC):
    """What a verified human or agent may do in one organization.

    `principal_id` is always who sent the request, never someone they claim to act for.

    Every tenant transaction compares it with the database again, so one that is outdated or was
    built by hand is refused.
    """

    kind: ClassVar[Literal["human", "agent"]]

    principal_id: PrincipalId
    organization_id: OrganizationId
    credential: PresentedCredential | None = field(default=None, kw_only=True)

    @property
    @abstractmethod
    def permissions(self) -> frozenset[Permission]: ...

    def allows(self, permission: Permission) -> bool:
        return permission in self.permissions

    def require(self, permission: Permission) -> None:
        if not self.allows(permission):
            raise PermissionDeniedError


@dataclass(frozen=True, slots=True)
class AccessContext(Access):
    """A human's verified role. Obtain it from `authorize` or `authenticate_credential`."""

    kind = "human"

    role: Role

    @property
    def permissions(self) -> frozenset[Permission]:
        held = _PERMISSIONS[self.role]
        return held if self.credential is None else held & self.credential.permissions


@dataclass(frozen=True, slots=True)
class AgentAccess(Access):
    """What both the agent and its credential allow. Obtain it from `authenticate_agent`."""

    kind = "agent"

    credential: PresentedCredential = field(kw_only=True)

    @property
    def permissions(self) -> frozenset[Permission]:
        return self.credential.permissions
