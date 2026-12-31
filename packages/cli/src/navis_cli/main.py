"""`navis`: log in with a credential, see what it opens, renew and revoke it."""

import argparse
import sys
from collections.abc import Iterator
from getpass import getpass
from typing import Any
from uuid import UUID

from navis_cli import storage
from navis_cli.storage import Login
from navis_sdk import Navis, NavisError, OrganizationAccess

_DAY = 86_400


class CommandError(Exception):
    """The message is for the user, and never contains a credential."""


def main() -> None:
    arguments = _parser().parse_args()
    try:
        arguments.run(arguments)
    except (CommandError, NavisError) as error:
        raise SystemExit(f"navis: {_clean(error)}") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="navis", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    login = commands.add_parser("login", help="store a credential, read from a prompt or stdin")
    login.add_argument("--server", help="for example https://navis.example.com")
    login.set_defaults(run=_log_in)

    commands.add_parser("whoami", help="show who you are").set_defaults(run=_whoami)
    commands.add_parser("orgs", help="list the organizations you can enter").set_defaults(run=_orgs)
    commands.add_parser("credentials", help="list your credentials").set_defaults(run=_credentials)

    renew = commands.add_parser("renew", help="replace the stored credential with a new one")
    renew.add_argument("--days", type=int, default=30, help="how long it lasts (default: 30)")
    renew.set_defaults(run=_renew)

    revoke = commands.add_parser("revoke", help="revoke a credential on the server")
    revoke.add_argument("id", nargs="?", help="as listed (default: the stored one)")
    revoke.set_defaults(run=_revoke)

    commands.add_parser("mcp", help="serve AI tools, which start this themselves").set_defaults(
        run=_serve_mcp
    )

    logout = commands.add_parser("logout", help="remove the stored credential from this computer")
    logout.set_defaults(run=_log_out)
    return parser


def _log_in(arguments: argparse.Namespace) -> None:
    server = arguments.server or storage.load_server()
    if server is None:
        raise CommandError("name your server, for example: navis login --server https://…")
    # Never an argument: other users of this computer could read it, and shells remember it.
    token = (getpass("Credential: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not token.startswith("navis_human_"):
        raise CommandError("that is not the credential of a human. They start with navis_human_")
    with Navis(server, token) as navis:
        identity = navis.identity()
    if not storage.save(Login(navis.server, token)):
        _note("This computer offers no keyring, so the credential is in a file only you can read.")
    print(f"Logged in to {navis.server} as {_clean(identity.display_name)}.")


def _whoami(_: argparse.Namespace) -> None:
    with _connect() as navis:
        identity = navis.identity()
    access = identity.access
    print(f"{_clean(identity.display_name)} ({identity.id}) at {navis.server}")
    print(f"Credential {access.credential_id}, until {access.expires_at}")
    print(f"Organization {access.organization_id}")
    print(f"Allows {_clean(', '.join(sorted(access.permissions)))}")


def _orgs(_: argparse.Namespace) -> None:
    with _connect() as navis:
        for item in _pages(navis, "/v1/organizations"):
            print("  ".join(_clean(item[name]) for name in ("id", "role", "kind", "name")))


def _credentials(_: argparse.Namespace) -> None:
    with _connect() as navis:
        for item in _pages(navis, _credentials_path(navis.identity().access)):
            state = "active" if item["is_active"] else "revoked" if item["revoked_at"] else "ended"
            print(f"{_clean(item['id'])}  {state}  until {_clean(item['expires_at'])}")


def _renew(arguments: argparse.Namespace) -> None:
    with _connect() as navis:
        path = f"{_credentials_path(navis.identity().access)}/renew"
        renewed = navis.request("POST", path, {"expires_in_seconds": arguments.days * _DAY})
    storage.save(Login(navis.server, renewed["token"]))
    print(f"Renewed until {_clean(renewed['expires_at'])}. The old credential no longer works.")


def _revoke(arguments: argparse.Namespace) -> None:
    with _connect() as navis:
        current = navis.identity().access
        try:
            credential_id = UUID(arguments.id) if arguments.id else current.credential_id
        except ValueError:
            raise CommandError("that is not the ID of a credential") from None
        navis.request("DELETE", f"{_credentials_path(current)}/{credential_id}")
    if credential_id == current.credential_id:
        storage.forget()
    print(f"Revoked {credential_id}.")


def _serve_mcp(_: argparse.Namespace) -> None:
    from navis_cli import mcp_server  # slow to import, and no other command needs it

    mcp_server.serve()


def _log_out(_: argparse.Namespace) -> None:
    storage.forget()
    print("Removed from this computer. To make the server refuse it too, use revoke before logout.")


def _connect() -> Navis:
    login = storage.load()
    if login is None:
        raise CommandError("you are not logged in. Use: navis login")
    return Navis(login.server, login.token)


def _credentials_path(access: OrganizationAccess) -> str:
    return f"/v1/organizations/{access.organization_id}/credentials"


def _pages(navis: Navis, path: str) -> Iterator[dict[str, Any]]:
    after = ""
    while True:
        page = navis.request("GET", f"{path}?limit=100{after}")
        yield from page["items"]
        if page["next"] is None:
            return
        after = f"&after={page['next']}"


def _clean(value: object) -> str:
    """Names come from other people, and must not control the terminal."""
    return "".join(character if character.isprintable() else "�" for character in str(value))


def _note(message: str) -> None:
    print(message, file=sys.stderr)


if __name__ == "__main__":
    main()
