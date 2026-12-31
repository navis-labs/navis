"""Connections that many tests use one after another."""

import psycopg
from psycopg.pq import TransactionStatus


class SharedConnection:
    """Opening one takes about seven round trips, which every test would wait for."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._connection: psycopg.Connection | None = None

    def get(self) -> psycopg.Connection:
        """The connection, or a new one if the last test left it broken or in a transaction."""
        if (
            self._connection is None
            or self._connection.info.transaction_status is not TransactionStatus.IDLE
        ):
            self.close()
            # Not prepared, because tests replace the tables that a prepared statement reads.
            self._connection = psycopg.connect(self.url, autocommit=True, prepare_threshold=None)
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
