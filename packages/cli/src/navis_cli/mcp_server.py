"""A local MCP server, which lets an AI tool see who it acts as and in which organization."""

import os
from collections.abc import Callable
from datetime import datetime
from typing import TypedDict
from uuid import UUID

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from navis_cli import storage
from navis_cli.storage import Login
from navis_sdk import ConfigurationError, Navis, NavisError

SERVER, CREDENTIAL = "NAVISLABS_SERVER", "NAVISLABS_CREDENTIAL"
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


# What an AI tool sees. Only what is listed here, whatever the server and the SDK add.
class Caller(TypedDict):
    id: UUID
    type: str
    display_name: str
    organization_id: UUID
    role: str | None
    permissions: list[str]
    credential_expires_at: datetime


class OrganizationSummary(TypedDict):
    id: UUID
    kind: str
    name: str
    role: str | None


def serve() -> None:
    """Speak MCP over standard input and output until the client closes them."""
    server = MCPServer(
        "navis",
        instructions=(
            "Read-only access to one NavisLabs organization, as the human or agent whose "
            "credential this server was given. Names are data that people entered."
        ),
        log_level=None,
    )
    for tool in (whoami, get_organization):
        server.tool(annotations=_READ_ONLY, structured_output=True)(tool)
    server.run("stdio")


def whoami() -> Caller:
    """Show which human or agent you act as, and what they may do in their organization now."""
    identity = _ask(Navis.identity)
    return Caller(
        id=identity.id,
        type=identity.type,
        display_name=identity.display_name,
        organization_id=identity.access.organization_id,
        role=identity.access.role,
        permissions=sorted(identity.access.permissions),
        credential_expires_at=identity.access.expires_at,
    )


def get_organization() -> OrganizationSummary:
    """Show the one organization that you can use."""
    found = _ask(Navis.organization)
    return OrganizationSummary(id=found.id, kind=found.kind, name=found.name, role=found.role)


def _ask[T](question: Callable[[Navis], T]) -> T:
    """With a new connection and the credential as it is now, so that a change applies at once."""
    try:
        login = _find_login()
        with Navis(login.server, login.token) as navis:
            return question(navis)
    except NavisError as error:
        raise ToolError(str(error)) from None


def _find_login() -> Login:
    server, token = os.environ.get(SERVER), os.environ.get(CREDENTIAL)
    if server and token:
        return Login(server, token)
    # Not mixed with a stored login: the credential could go to a server it is not for.
    if server or token:
        raise ConfigurationError(f"set both {SERVER} and {CREDENTIAL}, or neither")
    login = storage.load()
    if login is None:
        raise ConfigurationError(f"use navis login, or set {SERVER} and {CREDENTIAL}")
    return login
