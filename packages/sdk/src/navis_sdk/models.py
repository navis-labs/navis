"""What the server answers. New fields and new values of text fields are not errors."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Self
from uuid import UUID


@dataclass(frozen=True, slots=True)
class OrganizationAccess:
    """What the credential allowed when the server answered. It can change at any time."""

    organization_id: UUID
    role: str | None  # agents have none
    permissions: frozenset[str]
    credential_id: UUID
    expires_at: datetime

    @classmethod
    def parse(cls, value: Any) -> Self:
        permissions = value["permissions"]
        if not isinstance(permissions, list):
            raise TypeError
        role = value["role"]
        return cls(
            organization_id=UUID(value["organization_id"]),
            role=None if role is None else _text(role),
            permissions=frozenset(map(_text, permissions)),  # pyright: ignore[reportUnknownArgumentType]
            credential_id=UUID(value["credential_id"]),
            expires_at=datetime.fromisoformat(value["expires_at"]),
        )


@dataclass(frozen=True, slots=True)
class Identity:
    id: UUID
    type: str  # "human" or "agent"
    display_name: str
    access: OrganizationAccess

    @classmethod
    def parse(cls, value: Any) -> Self:
        return cls(
            id=UUID(value["id"]),
            type=_text(value["type"]),
            display_name=_text(value["display_name"]),
            access=OrganizationAccess.parse(value["access"]),
        )


@dataclass(frozen=True, slots=True)
class Organization:
    id: UUID
    kind: str
    name: str
    role: str | None  # the caller's. Agents have none

    @classmethod
    def parse(cls, value: Any) -> Self:
        role = value["role"]
        return cls(
            id=UUID(value["id"]),
            kind=_text(value["kind"]),
            name=_text(value["name"]),
            role=None if role is None else _text(role),
        )


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError
    return value
