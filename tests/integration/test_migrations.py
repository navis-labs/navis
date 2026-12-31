"""The real Alembic environment, through Neon's direct endpoint, on an empty database."""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import LiteralString

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import Engine, event
from sqlalchemy.exc import IntegrityError, OperationalError

from navis.platform.config import Settings
from navis.platform.database import TCP_KEEPALIVE
from tests.support.app import UNREACHABLE_DATABASE_URL
from tests.support.connection import SharedConnection
from tests.support.runtime_role import MIGRATION_ROLE

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "0001_baseline"
HEAD = ScriptDirectory(ROOT / "migrations").get_current_head()

pytestmark = pytest.mark.usefixtures("empty_database")


@pytest.fixture
def alembic(settings: Settings) -> Config:
    config = Config(ROOT / "alembic.ini", stdout=StringIO())
    config.attributes["settings"] = settings
    return config


def applied(admin: psycopg.Connection) -> list[str]:
    return [row[0] for row in admin.execute("SELECT version_num FROM alembic_version")]


def test_upgrade_from_empty_is_committed_and_repeatable(
    alembic: Config, admin: psycopg.Connection
) -> None:
    command.upgrade(alembic, "head")
    heads = ScriptDirectory.from_config(alembic).get_heads()
    assert applied(admin) == heads
    command.upgrade(alembic, "head")
    assert applied(admin) == heads


def nothing_is_left(admin: psycopg.Connection) -> bool:
    left_over = admin.execute(
        "SELECT proname::text FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
        "UNION ALL SELECT tablename::text FROM pg_tables WHERE schemaname = 'public'"
    ).fetchall()
    return applied(admin) == [] and left_over == [("alembic_version",)]


@pytest.mark.usefixtures("migrated")
def test_a_downgrade_leaves_nothing(alembic: Config, admin: psycopg.Connection) -> None:
    assert applied(admin) == [HEAD]
    command.downgrade(alembic, "base")
    assert nothing_is_left(admin)


@pytest.mark.usefixtures("migrated")
def test_upgrade_again_after_a_downgrade(
    alembic: Config, admin: psycopg.Connection, migration_connection: SharedConnection
) -> None:
    """The downgrade is the same as above, but sent as one script."""
    script = Config(alembic.config_file_name, output_buffer=StringIO())
    script.attributes["settings"] = alembic.attributes["settings"]
    command.downgrade(script, "head:base", sql=True)
    assert isinstance(script.output_buffer, StringIO)
    migration_connection.get().execute(script.output_buffer.getvalue().encode())
    assert nothing_is_left(admin)
    command.upgrade(alembic, "head")
    assert len(applied(admin)) == 1


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE organizations SET status = 'suspended'",
        "UPDATE memberships SET status = 'removed'",
    ],
)
def test_a_downgrade_never_gives_access_back(
    alembic: Config, admin: psycopg.Connection, change: LiteralString
) -> None:
    command.upgrade(alembic, "0004_organization_management")
    admin.execute(
        "INSERT INTO principals (id, kind, status) VALUES (uuidv7(), 'human', 'active');"
        "INSERT INTO human_identities SELECT id, 'human', 'Priya Raman' FROM principals;"
        "INSERT INTO organizations (kind, name) VALUES ('shared', 'Northwind Labs');"
        "INSERT INTO memberships (organization_id, principal_id, role, status) "
        "SELECT organizations.id, principals.id, 'owner', 'active' FROM organizations, principals"
    )
    admin.execute(change)
    with pytest.raises(IntegrityError, match="violated by some row"):
        command.downgrade(alembic, "0003_human_login")
    assert applied(admin) == ["0004_organization_management"]


@pytest.mark.parametrize(
    ("version", "previous", "action"),
    [
        ("0005_invitations", "0004_organization_management", "ownership.transferred"),
        ("0006_agents", "0005_invitations", "agent.registered"),
        ("0007_human_credentials", "0006_agents", "human_credential.issued"),
    ],
)
def test_a_downgrade_never_discards_what_was_recorded(
    alembic: Config, admin: psycopg.Connection, version: str, previous: str, action: str
) -> None:
    command.upgrade(alembic, version)
    admin.execute(
        "INSERT INTO principals (id, kind, status) VALUES (uuidv7(), 'human', 'active');"
        "INSERT INTO organizations (kind, name) VALUES ('shared', 'Northwind Labs')"
    )
    admin.execute(
        "INSERT INTO security_events (organization_id, actor_id, action, changes) "
        "SELECT organizations.id, principals.id, %s, '{}' FROM organizations, principals",
        [action],
    )
    with pytest.raises(IntegrityError, match="violated by some row"):
        command.downgrade(alembic, previous)
    assert applied(admin) == [version]


def test_models_and_migrations_agree(alembic: Config) -> None:
    command.upgrade(alembic, "head")
    command.check(alembic)


# Everything that decides what the application may see and do.
CATALOG: LiteralString = """
SELECT 'table', concat_ws(' ', relname, relkind, relrowsecurity, relforcerowsecurity,
                          pg_get_userbyid(relowner), relacl)
FROM pg_class WHERE relnamespace = 'public'::regnamespace
UNION ALL
SELECT 'column', concat_ws(' ', attrelid::regclass, attnum, attname,
                           format_type(atttypid, atttypmod), attnotnull, attacl,
                           pg_get_expr(adbin, adrelid))
FROM pg_attribute LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
WHERE attnum > 0 AND attrelid IN
      (SELECT oid FROM pg_class WHERE relnamespace = 'public'::regnamespace)
UNION ALL
SELECT 'constraint', concat_ws(' ', conrelid::regclass, conname, convalidated,
                               pg_get_constraintdef(oid))
FROM pg_constraint WHERE connamespace = 'public'::regnamespace
UNION ALL
SELECT 'index', indexdef FROM pg_indexes WHERE schemaname = 'public'
UNION ALL
SELECT 'policy', concat_ws(' ', tablename, policyname, permissive, roles, cmd, qual, with_check)
FROM pg_policies WHERE schemaname = 'public'
UNION ALL
SELECT 'function', concat_ws(' ', pg_get_functiondef(oid), pg_get_userbyid(proowner), proacl)
FROM pg_proc WHERE pronamespace = 'public'::regnamespace
UNION ALL
SELECT 'trigger', pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal
UNION ALL
SELECT 'schema', concat_ws(' ', pg_get_userbyid(nspowner), nspacl)
FROM pg_namespace WHERE nspname = 'public'
UNION ALL
SELECT 'version', version_num FROM alembic_version
ORDER BY 1, 2
"""


def test_other_tests_use_the_schema_that_alembic_creates(
    alembic: Config, migrated: psycopg.Connection
) -> None:
    """`migrated` sends the same migrations as one script."""
    from_script = migrated.execute(CATALOG).fetchall()
    migrated.execute("DROP SCHEMA public CASCADE")
    migrated.execute(
        sql.SQL("CREATE SCHEMA public AUTHORIZATION {}").format(sql.Identifier(MIGRATION_ROLE))
    )
    command.upgrade(alembic, "head")
    from_alembic = migrated.execute(CATALOG).fetchall()
    assert {kind for kind, _ in from_alembic} == {
        "table",
        "column",
        "constraint",
        "index",
        "policy",
        "function",
        "trigger",
        "schema",
        "version",
    }
    assert from_script == from_alembic


type Command = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def real_command(settings: Settings, tmp_path: Path) -> Command:
    """The real `alembic`, on a copy of the project."""
    ignore = shutil.ignore_patterns("__pycache__")
    for name in ("src", "migrations"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=ignore)
    shutil.copy(ROOT / "alembic.ini", tmp_path)

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        assert settings.direct_database_url is not None
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("NAVIS_")}
        return subprocess.run(
            [sys.executable, "-m", "alembic", *arguments],
            cwd=tmp_path,
            env=inherited
            | {
                "PYTHONPATH": str(tmp_path / "src"),
                "NAVIS_ENVIRONMENT": "test",
                "NAVIS_DATABASE_URL": settings.database_url.get_secret_value(),
                "NAVIS_DIRECT_DATABASE_URL": settings.direct_database_url.get_secret_value(),
            },
            capture_output=True,
            text=True,
            timeout=50,
            check=False,
        )

    return run


def test_the_real_command_upgrades_and_finds_no_difference(real_command: Command) -> None:
    assert real_command("upgrade", "head").returncode == 0
    assert real_command("check").returncode == 0


@pytest.mark.usefixtures("migrated")
def test_a_model_that_nothing_registered_is_still_detected(
    real_command: Command, tmp_path: Path
) -> None:
    module = tmp_path / "src" / "navis" / "example"
    module.mkdir()
    (module / "__init__.py").touch()
    (module / "tables.py").write_text(
        "from sqlalchemy.orm import Mapped, mapped_column\n"
        "from navis.platform.database import Base\n\n\n"
        "class Example(Base):\n"
        "    __tablename__ = 'examples'\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
    )
    result = real_command("check")
    assert result.returncode != 0
    assert "examples" in result.stdout + result.stderr


def test_migration_connections_notice_a_server_that_vanished(alembic: Config) -> None:
    parameters: list[dict[str, str]] = []

    def record(connection: psycopg.Connection, _: object) -> None:
        parameters.append(connection.info.get_parameters())

    event.listen(Engine, "connect", record)
    try:
        command.upgrade(alembic, "head")
    finally:
        event.remove(Engine, "connect", record)
    (used,) = parameters
    assert used.items() >= {name: str(value) for name, value in TCP_KEEPALIVE.items()}.items()


def test_two_migrations_cannot_run_at_once(alembic: Config, admin: psycopg.Connection) -> None:
    admin.execute("SELECT pg_advisory_lock(7310442001)")
    with pytest.raises(RuntimeError, match="another migration is already running"):
        command.upgrade(alembic, "head")
    admin.execute("SELECT pg_advisory_unlock_all()")
    command.upgrade(alembic, "head")


def test_migrations_use_the_direct_url_and_never_the_runtime_url(
    alembic: Config, settings: Settings, admin: psycopg.Connection
) -> None:
    runtime_broken = {"database_url": SecretStr(UNREACHABLE_DATABASE_URL)}
    alembic.attributes["settings"] = settings.model_copy(update=runtime_broken)
    command.upgrade(alembic, "head")
    assert applied(admin) == [HEAD]

    alembic.attributes["settings"] = settings.model_copy(update={"direct_database_url": None})
    with pytest.raises(CommandError, match="NAVIS_DIRECT_DATABASE_URL is required"):
        command.upgrade(alembic, "head")


def test_a_migration_gives_up_when_a_table_is_locked(
    alembic: Config, database_url: str, admin: psycopg.Connection
) -> None:
    command.upgrade(alembic, "head")
    with psycopg.connect(database_url) as blocker:
        blocker.execute("LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(OperationalError, match="lock timeout"):
            command.downgrade(alembic, "base")
    assert applied(admin) == [HEAD]


def test_sql_can_be_reviewed_without_applying_it(
    alembic: Config, admin: psycopg.Connection
) -> None:
    alembic.output_buffer = buffer = StringIO()
    command.upgrade(alembic, "head", sql=True)
    assert "CREATE TABLE alembic_version" in buffer.getvalue()
    assert BASELINE in buffer.getvalue()
    tables = admin.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'").fetchone()
    assert tables == (0,)
