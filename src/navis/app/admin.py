"""`navis-admin`: what the operator of a self-hosted server does without a login provider.

Prints the new credential, and nothing else, to standard output.
"""

import argparse
import asyncio
import sys
from datetime import timedelta

import psycopg
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from navis.iam.api import (
    MAX_LIFETIME,
    Name,
    OrganizationKind,
    ProvisionedOwner,
    ProvisioningError,
    bootstrap,
    recover_owner,
)
from navis.platform.config import ConfigurationError, Settings, load_settings
from navis.platform.database import Database, UnsafeDatabaseRoleError
from navis.platform.logging import configure_logging


def main() -> None:
    arguments = _parser().parse_args()
    try:
        settings = load_settings().for_operator()
        configure_logging(settings, sys.stderr)
        owner, token = asyncio.run(_run(settings, arguments))
    except (ConfigurationError, ProvisioningError) as error:
        raise SystemExit(str(error)) from None
    except UnsafeDatabaseRoleError:
        raise SystemExit(
            "The login in NAVIS_OPERATOR_DATABASE_URL has too many privileges. See ADR 0006."
        ) from None
    except SQLAlchemyError as error:
        raise SystemExit(_explain(error)) from None
    print(
        f"User {owner.principal_id} owns organization {owner.organization_id}.\n"
        f"Their credential works until {owner.credential.expires_at:%Y-%m-%d %H:%M} UTC "
        "and is shown only now:",
        file=sys.stderr,
    )
    print(token)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="navis-admin", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(required=True, dest="command", metavar="COMMAND")
    first = commands.add_parser("bootstrap", help="create the first owner and organization, once")
    first.add_argument("--name", type=_name, required=True, help="of the owner")
    first.add_argument("--organization", type=_name, required=True, help="its name")
    first.add_argument("--shared", action="store_true", help="a shared one, not a personal one")
    again = commands.add_parser(
        "recover-owner", help="replace all credentials of the owner that bootstrap created"
    )
    for command in (first, again):
        command.add_argument(
            "--days", type=_lifetime, default="30", help="how long the credential lasts (30)"
        )
    return parser


def _name(value: str) -> str:
    try:
        return TypeAdapter[str](Name).validate_python(value)
    except ValidationError:
        raise argparse.ArgumentTypeError("must be one line of 1 to 200 characters") from None


def _lifetime(value: str) -> timedelta:
    if not value.isdecimal() or not 1 <= int(value) <= MAX_LIFETIME.days:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_LIFETIME.days}")
    return timedelta(days=int(value))


async def _run(settings: Settings, arguments: argparse.Namespace) -> tuple[ProvisionedOwner, str]:
    database = Database(settings)
    try:
        async with database.session() as session:
            if arguments.command == "recover-owner":
                return await recover_owner(session, lifetime=arguments.days)
            return await bootstrap(
                session,
                display_name=arguments.name,
                organization_name=arguments.organization,
                kind=OrganizationKind.SHARED if arguments.shared else OrganizationKind.PERSONAL,
                lifetime=arguments.days,
            )
    finally:
        await database.close()


def _explain(error: SQLAlchemyError) -> str:
    cause = error.orig if isinstance(error, DBAPIError) else None
    match cause:
        case psycopg.errors.InsufficientPrivilege():
            return "The login in NAVIS_OPERATOR_DATABASE_URL does not belong to navis_operator."
        case psycopg.errors.UndefinedTable() | psycopg.errors.UndefinedFunction():
            return "The database is not up to date. Run: alembic upgrade head"
        case psycopg.Error(sqlstate=str(code)):
            return f"The database refused this (SQLSTATE {code}). Nothing was changed."
        case _:
            return "The database did not answer. Check whether anything was changed: run it again."


if __name__ == "__main__":
    main()
