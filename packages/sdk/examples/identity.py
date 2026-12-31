"""Show who a NavisLabs credential belongs to, and the organization it opens.

Setup, from the repository root:

1. Install the locked dependencies: ``uv sync --locked``
2. Put the server in the environment, and read the credential without echoing
   it, so it never lands in your shell history. Never commit a credential,
   paste it into source code, or print it:

       export NAVISLABS_SERVER="https://navis.example.com"
       read -r -s -p "NavisLabs credential: " NAVISLABS_CREDENTIAL; echo
       export NAVISLABS_CREDENTIAL

   A secret manager that injects the variable works just as well.

3. Run the example: ``uv run python packages/sdk/examples/identity.py``

The same code works for both kinds of credential. A human credential reports the
human, their role in its one organization, and what both allow. An agent
credential reports the agent itself -- never its sponsor -- with no role, scoped
to its one organization. Reading the organization needs the ``organization:read``
permission; without it the identity still shows who the credential belongs to,
but the organization request is refused. The server decides at every request,
so this output describes the moment it ran, not a permission to keep.
"""

import os
import sys
from collections.abc import Mapping

from navis_sdk import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    Identity,
    Navis,
    NavisError,
    Organization,
    PermissionDeniedError,
)

SERVER = "NAVISLABS_SERVER"
CREDENTIAL = "NAVISLABS_CREDENTIAL"


def main(environment: Mapping[str, str] | None = None) -> int:
    """Print the identity and organization the credential opens, or why not."""
    values = os.environ if environment is None else environment
    server = values.get(SERVER, "")
    credential = values.get(CREDENTIAL, "")
    missing = [name for name, value in ((SERVER, server), (CREDENTIAL, credential)) if not value]
    if missing:
        print(
            f"Set {' and '.join(missing)} first; see the setup at the top of this file.",
            file=sys.stderr,
        )
        return 2

    try:
        with Navis(server, credential, timeout=10) as navis:
            identity = navis.identity()
            try:
                organization = navis.organization(identity.access.organization_id)
            except PermissionDeniedError as error:
                return _refused(
                    "The credential was accepted, but reading its organization "
                    "needs the organization:read permission",
                    error,
                )
    except AuthenticationError as error:
        return _refused("The server did not accept this credential", error)
    except PermissionDeniedError as error:
        return _refused("This credential may not read its identity", error)
    except ConfigurationError as error:
        print(f"Configuration problem: {error}", file=sys.stderr)
        return 2
    except NavisError as error:
        print(f"Could not ask the server: {error}", file=sys.stderr)
        return 1

    _show(identity, organization)
    return 0


def _show(identity: Identity, organization: Organization) -> None:
    access = identity.access
    print(f"Identity: {identity.display_name} ({identity.type}, {identity.id})")
    if identity.type == "agent":
        print("An agent credential acts as the agent itself, in one organization, with no role.")
    elif identity.type == "human":
        print("A human credential acts as the human, in the one organization it opens.")
    print(f"Organization: {organization.name} ({organization.kind}, {organization.id})")
    print(f"Role: {access.role if access.role is not None else 'none'}")
    permissions = ", ".join(sorted(access.permissions)) or "none"
    print(f"Permissions now: {permissions}")
    print(f"Credential expires: {access.expires_at.isoformat()}")


def _refused(message: str, error: ApiError) -> int:
    # The SDK keeps the credential out of its errors; code and request_id are
    # safe to show and find the request in the server's log.
    request = f", request {error.request_id}" if error.request_id else ""
    print(f"{message} [{error.code}{request}].", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
