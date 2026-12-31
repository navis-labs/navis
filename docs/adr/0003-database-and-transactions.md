# 0003: Database and transactions

**Status:** accepted, December 2026

## Context

Every later module will store data. How sessions, transactions and migrations work must be
settled before the first table exists, because changing it later touches every module.

## Decision

1. **PostgreSQL is the only system of record**, hosted by Neon in production
   ([ADR 0005](0005-neon-postgresql.md)). Caches and queues added later must be
   rebuildable from it.
2. **Services own transactions.** They open one explicitly with `session.begin()`.
   Repositories never commit, and the request dependency never commits.
3. **One session per request or task.**
4. **No external calls inside a transaction.**
5. **Alembic alone changes the schema**, in one linear history, as a separate release step over
   a direct connection.
6. **The application starts even if the database is down.** It reports itself as not ready
   and recovers without a restart.

The practical rules are in [database strategy](../architecture/database-strategy.md).

## Alternatives

- **Commit automatically at the end of each request.** Less code, but the commit can fail after
  the endpoint has chosen its response, and the transaction boundary becomes invisible.
- **Migrate at application startup.** Processes starting together would race, and a failed
  migration would become a failed deployment of every process.
- **Exit if the database is unreachable at startup.** A short outage would become a restart
  loop.
- **An empty history with no baseline.** A baseline gives every database a known starting
  revision and lets the migration tooling be tested now.

## Consequences

- Forgetting `session.begin()` silently discards writes. Tests must check stored results from
  a separate connection, not just the response.
- Deployment must run migrations before starting a new version.
- When events are added, they can be stored in the same transaction as the change they
  describe, because services control the transaction.
