"""Alembic environment. Always uses the direct database URL.

Neon's pooled endpoint cannot run migrations safely: the lock below and the SET
statements belong to a session, and the pooler does not keep one.

Alembic runs this file. Tests call the same code through `alembic.command` and pass
their own settings in `config.attributes`, so they never depend on the shell.
"""

from typing import cast

from alembic import context
from alembic.util import CommandError
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

import navis
from navis.platform.config import ConfigurationError, Settings, load_settings
from navis.platform.database import TCP_KEEPALIVE, Base, import_all_modules
from navis.platform.logging import configure_logging

import_all_modules(navis)

# Arbitrary constant, shared by every process that migrates this database.
MIGRATION_LOCK_ID = 7_310_442_001


def _settings() -> Settings:
    injected = context.config.attributes.get("settings")
    if injected is not None:
        return cast("Settings", injected)
    settings = load_settings()
    configure_logging(settings)
    return settings


def run_offline(settings: Settings) -> None:
    """Print SQL for review, without connecting."""
    context.configure(
        url=settings.migration_url,
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_online(settings: Settings) -> None:
    engine = create_engine(
        settings.migration_url,
        poolclass=NullPool,
        hide_parameters=True,
        connect_args={
            **TCP_KEEPALIVE,
            "application_name": f"{settings.service_name}-migrations",
            "connect_timeout": settings.database_connect_timeout_seconds,
        },
    )
    with engine.connect() as connection:
        # Waiting for a table lock blocks every query queued behind it, so give up early.
        # Long-running statements are allowed: index builds take time.
        connection.execute(text("SET lock_timeout = '5s'"))
        connection.execute(text("SET timezone = 'UTC'"))
        acquired = connection.scalar(
            text("SELECT pg_try_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID}
        )
        # Keep the settings above and end the implicit transaction. Otherwise Alembic would
        # join it and never commit.
        connection.commit()
        if not acquired:
            raise RuntimeError("another migration is already running against this database")
        context.configure(
            connection=connection,
            target_metadata=Base.metadata,
            compare_server_default=True,
            # One failed revision does not undo the ones before it.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


try:
    if context.is_offline_mode():
        run_offline(_settings())
    else:
        run_online(_settings())
except ConfigurationError as error:
    # Alembic prints this kind of error as a message, without a traceback.
    raise CommandError(str(error)) from None
