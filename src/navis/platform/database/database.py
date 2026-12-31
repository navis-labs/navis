"""Owner of the connection pool for one process."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakSet

import psycopg
from psycopg import waiting
from psycopg.abc import PQGen
from psycopg.pq import TransactionStatus
from sqlalchemy import Connection, event, text
from sqlalchemy.exc import DBAPIError, InvalidatePoolError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry

from navis.platform.config import Settings
from navis.platform.database.roles import LOGIN_IS_RESTRICTED, UnsafeDatabaseRoleError
from navis.platform.logging import get_logger

# Notices a server that vanished without closing the connection within about a minute. The
# operating system defaults take from 15 minutes to over two hours.
TCP_KEEPALIVE = {
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 30_000,
}

_IDLE_TRANSACTION_TIMEOUT_MS = 60_000
# A cancel opens a TLS connection of its own, which takes about four round trips. Without it, a
# query keeps its locks until its statement timeout.
_CANCEL_TIMEOUT_SECONDS = 1.5
_CLOSE_TIMEOUT_SECONDS = 1.75  # longer, so that requests cancelled by a shutdown can clean up
logger = get_logger(__name__)
# SQLSTATE class 25: the transaction was misused, for example left idle for too long.
_INVALID_TRANSACTION_STATE = "25"

_CHECK = text(f"SELECT {LOGIN_IS_RESTRICTED}")

type _CheckError = SQLAlchemyError | OSError | UnsafeDatabaseRoleError


class DatabaseUnavailableError(Exception):
    """PostgreSQL did not answer a check, or its login is unsafe for requests."""


class CommitOutcomeUnknownError(psycopg.OperationalError):
    """The connection was lost during COMMIT, so the work may or may not have been saved."""


def is_unavailable(error: SQLAlchemyError) -> bool:
    """Tell a missing connection from a failed statement, such as one that ran too long."""
    if not isinstance(error, DBAPIError):
        return isinstance(error, PoolTimeoutError)
    if isinstance(error.orig, CommitOutcomeUnknownError):
        return False  # "unavailable" would tell the client that a retry is safe
    code = error.orig.sqlstate if isinstance(error.orig, psycopg.Error) else None
    if code is not None:
        # PostgreSQL also ends the connection to punish a fault of ours.
        return error.connection_invalidated and not code.startswith(_INVALID_TRANSACTION_STATE)
    # PostgreSQL's own errors always carry a code, so without one it did not answer.
    return error.connection_invalidated or isinstance(error.orig, psycopg.OperationalError)


class Database:
    """Creates sessions from a pool. Constructing it does not open a connection.

    The caller of `session()` owns the transaction and must open it explicitly:

        async with database.session() as session, session.begin():
            ...

    Use one session per request or task. Sessions are not safe to share.

    On Neon, connections go through a pooler, which may run each transaction
    on a different server connection. Nothing that outlives a transaction works there:
    no SET, LISTEN, temporary tables kept across commits, or session advisory locks.
    """

    def __init__(self, settings: Settings) -> None:
        self._health_timeout = settings.database_health_timeout_seconds
        self._connections: WeakSet[_Connection] = WeakSet()
        self._engine = self._create_engine(
            settings,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            # Neon's pooler may queue a statement before PostgreSQL starts timing it.
            # That is a wait for a connection too, so it gets the same allowance.
            answer_timeout=(
                settings.database_statement_timeout_ms / 1000
                + settings.database_pool_timeout_seconds
            ),
        )
        _limit_transactions(self._engine, settings.database_statement_timeout_ms)
        self._sessions = async_sessionmaker(
            self._engine,
            expire_on_commit=False,
            # By default a closed session reopens when used, and nothing closes it again.
            close_resets_only=False,
        )
        # Checks have one connection of their own. Sharing the pool would report a healthy
        # database as unavailable whenever requests are using every connection.
        # Without a transaction around its one query, a check takes two round trips, not four.
        self._health_engine = self._create_engine(
            settings,
            pool_size=1,
            max_overflow=0,
            answer_timeout=self._health_timeout,
            pool_pre_ping=True,
        )
        self._running_check: asyncio.Task[_CheckError | None] | None = None
        self._closing: asyncio.Task[None] | None = None

    def session(self) -> AsyncSession:
        """Return a new session. Closing it is final and rolls back anything not committed."""
        if self._closing is not None:
            raise RuntimeError("database is closed")
        return self._sessions()

    async def check(self) -> None:
        """Run a real query, or raise. Concurrent callers share it.

        A caller waits no longer than the health timeout, but the check goes on. Opening a
        connection may take longer than that, for example while Neon starts a suspended
        compute, and starting over for each caller would then never succeed.
        """
        if self._closing is not None:
            raise DatabaseUnavailableError("database is closed")
        if self._running_check is None or self._running_check.done():
            self._running_check = asyncio.create_task(self._check())
            self._running_check.add_done_callback(_observe_task)
        try:
            async with asyncio.timeout(self._health_timeout):
                error = await asyncio.shield(self._running_check)
        except TimeoutError as timeout:
            raise DatabaseUnavailableError("database did not answer in time") from timeout
        if error is not None:
            raise DatabaseUnavailableError("database check failed") from error

    async def _check(self) -> _CheckError | None:
        try:
            async with self._health_engine.connect() as connection:
                if not await connection.scalar(_CHECK):
                    return UnsafeDatabaseRoleError()
        except (SQLAlchemyError, OSError) as error:
            return error
        return None

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
            self._closing.add_done_callback(_observe_task)
        await asyncio.shield(self._closing)

    async def _close(self) -> None:
        """Close every connection, also those of requests that are still running."""
        check = self._running_check
        if check is not None:
            check.cancel()
        try:
            await self._health_engine.dispose()
            await self._engine.dispose()
            async with asyncio.timeout(_CLOSE_TIMEOUT_SECONDS):
                if check is not None:
                    await asyncio.wait({check})
                # Those in use are closed when they are given back. See `_create_engine`.
                while self._open_connections():  # noqa: ASYNC110, closing them signals nothing
                    await asyncio.sleep(0.01)
        except TimeoutError:
            logger.warning("database_closed_during_requests", count=len(self._open_connections()))
        finally:
            for connection in self._open_connections():
                connection.pgconn.finish()

    def _open_connections(self) -> list[_Connection]:
        return [connection for connection in self._connections if not connection.closed]

    def _create_engine(
        self, settings: Settings, *, answer_timeout: float, **pool: int
    ) -> AsyncEngine:
        async def connect(*args: Any, **kwargs: Any) -> _Connection:
            connection = await _Connection.connect(*args, **kwargs)
            connection.answer_timeout = answer_timeout
            self._connections.add(connection)
            return connection

        engine = _create_engine(settings, connect, **pool)

        @event.listens_for(engine.sync_engine, "checkin")
        def give_back(connection: Any, _: object) -> None:  # pyright: ignore[reportUnusedFunction]
            # Its pool is gone after `close()`, so nothing else would ever close it.
            if self._closing is not None and connection is not None:
                connection.driver_connection.pgconn.finish()

        return engine


def _observe_task(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("database_task_failed", exc_info=error)


def _create_engine(
    settings: Settings,
    connect: Callable[..., Awaitable[_Connection]],
    **pool: int,
) -> AsyncEngine:
    return create_async_engine(
        settings.sqlalchemy_url,
        **pool,
        pool_timeout=settings.database_pool_timeout_seconds,
        pool_recycle=settings.database_pool_recycle_seconds,
        # Keeps bound values, which may be customer data, out of error messages.
        hide_parameters=True,
        # Otherwise SQLAlchemy looks for this extension, which we do not use, in three more
        # round trips before the first query.
        use_native_hstore=False,
        connect_args={
            **TCP_KEEPALIVE,
            "async_creator_fn": connect,
            # `_limit_transactions` begins them instead of psycopg.
            "autocommit": True,
            "application_name": settings.service_name,
            "connect_timeout": settings.database_connect_timeout_seconds,
            # Plans cached on pooled server connections outlive migrations and can
            # then fail. Each statement is planned when it runs instead.
            "prepare_threshold": None,
        },
    )


class _Connection(psycopg.AsyncConnection[Any]):
    """Gives up on a server that is connected but does not answer.

    PostgreSQL enforces the statement timeout itself, so it cannot help in that case, and
    keepalives see a healthy network.
    """

    answer_timeout: float | None = None

    async def wait[T](
        self,
        gen: PQGen[T],
        interval: float = 0.1,
        timeout: float | None = None,  # noqa: ASYNC109, psycopg's signature
    ) -> T:
        try:
            return await waiting.wait_async(
                gen,
                self.pgconn.socket,
                interval=interval,
                timeout=timeout if timeout is not None else self.answer_timeout,
            )
        except asyncio.CancelledError:
            # Cancellation uses another connection, which may also be unreachable.
            # Always discard the interrupted socket rather than reusing a late answer.
            try:
                async with asyncio.timeout(_CANCEL_TIMEOUT_SECONDS):
                    await self.cancel_safe(timeout=_CANCEL_TIMEOUT_SECONDS)
            except psycopg.Error, OSError:
                pass
            finally:
                self.pgconn.finish()
            raise
        except psycopg.OperationalError:
            if self.info.transaction_status is TransactionStatus.ACTIVE:
                self.pgconn.finish()  # a late answer would be taken for the next one
            raise

    async def commit(self) -> None:
        try:
            await super().commit()
        except psycopg.Error as error:  # PgBouncer's answer to a crash is an InternalError
            if self.closed:
                raise CommitOutcomeUnknownError(str(error)) from error
            raise


def _limit_transactions(engine: AsyncEngine, statement_timeout_ms: int) -> None:
    """Begin every transaction, with its limits, in one round trip.

    Neon's pooler rejects the limits as connection options, and a plain SET would leak to
    whichever client uses the same server connection next.
    """
    begin = (
        "BEGIN; "
        f"SET LOCAL statement_timeout = {statement_timeout_ms:d}; "
        f"SET LOCAL idle_in_transaction_session_timeout = {_IDLE_TRANSACTION_TIMEOUT_MS:d}; "
        "SET LOCAL timezone = 'UTC'"
    )

    @event.listens_for(engine.sync_engine, "checkout")
    def begin_first(connection: Any, record: ConnectionPoolEntry, _: object) -> None:  # pyright: ignore[reportUnusedFunction]
        """Replaces connections that died while idle, so that recovery needs no restart.

        `pool_pre_ping` would ask in a round trip of its own. Nothing is lost if this fails.
        """
        was_used = record.info.get("used", False)
        record.info["used"] = True  # forgotten when the pool replaces the connection
        cursor = connection.cursor()
        try:
            cursor.execute(begin)
        except (psycopg.Error, OSError) as error:
            if was_used:
                raise InvalidatePoolError from error  # the pool then opens another
            raise
        finally:
            cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def begin_next(connection: Connection) -> None:  # pyright: ignore[reportUnusedFunction]
        """For whoever keeps a connection for several transactions. Sessions do not."""
        driver = connection.connection.driver_connection
        if driver is not None and driver.info.transaction_status is TransactionStatus.IDLE:
            # PostgreSQL accepts several statements at once only without parameters.
            connection.exec_driver_sql(begin, execution_options={"no_parameters": True})
