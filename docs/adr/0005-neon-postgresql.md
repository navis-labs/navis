# 0005: Neon PostgreSQL in every environment

**Status:** accepted, December 2026. This is a founder decision and is mandatory for NavisLabs
Cloud. Amended the same month: the open core can be self-hosted, and development and tests also use
Neon.

## Context

NavisLabs uses [Neon](https://neon.com) as its managed PostgreSQL provider. Neon offers two
endpoints for each database, and they behave differently:

| | Pooled | Direct |
|---|---|---|
| Hostname | `ep-name-123456-pooler.<region>.aws.neon.tech` | `ep-name-123456.<region>.aws.neon.tech` |
| What answers | PgBouncer in transaction mode | PostgreSQL |
| Client connections | Up to 10,000 | Limited by the compute size |
| State between transactions | **Not kept.** Each transaction may use another server connection | Kept |

Our first implementation sent `statement_timeout` as a connection option. PgBouncer rejects
that, so the application could not have connected to the pooled endpoint.

## Decision

1. **Hosted production uses Neon PostgreSQL.** The application refuses to start in production
   with any other host, unless `NAVIS_DATABASE_PROVIDER=postgresql` declares a self-hosted
   deployment. It is never inferred from the URL, so a wrong URL in NavisLabs Cloud still fails.
   No other database engine is used in any environment.
2. **The application uses the pooled endpoint and migrations the direct one**, each with its own
   [variable](../architecture/database-strategy.md#connection-roles). Migrations never fall back to
   the runtime URL.
3. **The server must be authenticated, not just the connection encrypted.** All URLs that
   leave the machine need
   `sslmode=require` with `channel_binding=require` (what the Neon console provides), or
   `sslmode=verify-full`.
4. **Runtime code relies on no state that outlives a transaction.** Timeouts are set at the
   start of each transaction and end with it.
5. **Keep a small client pool** of at most 10 connections per process by default.
6. **Development and integration tests use Neon too.** Contributors install no database.
   Development uses its own branch, which is schema only if its project also holds production.
   Every test run creates its own branch of a separate, empty project and deletes it. Production
   data is never branched for development or tests.

## Why a client pool as well as Neon's

Without one, every transaction would open a new TLS connection and authenticate again. A small
pool keeps a few connections warm. This is cheap on Neon's side: in transaction mode, an idle
client connection holds no PostgreSQL connection. A large client pool would only move the queue
into the pooler.

## Why not prepared statements

Neon's pooler supports them, but they are off. A plan cached on a pooled server connection can
outlive a migration and then fail with "cached plan must not change result type". Reconsider if
measurements show that planning time matters.

## Alternatives

- **Use the direct endpoint for everything.** Simpler, but the connection limit becomes a limit
  on how many processes can run.
- **Set timeouts with `ALTER ROLE`.** This moves configuration out of
  the code and applies only to new server connections.
- **No client pool (`NullPool`).** Pays the connection cost on every transaction.

## Consequences

- Each transaction needs limits of its own. They are sent in one message with `BEGIN`, so they cost no
  extra round trip. Every other statement does: keep the application in the same region as the database.
- `LISTEN`, session advisory locks, `SET` and temporary tables that outlive a transaction are
  unavailable to runtime code. A feature that needs them must use a direct connection and
  needs its own decision.
- Integration tests need a network connection and access to a Neon test project. They are slower than
  on a local database, but test the real pooler, TLS and connection limits.
- Failures behind the pooler, between PgBouncer and PostgreSQL, can no longer be simulated by
  cutting the network. Tests end the server process instead, which the client sees the same way.
- Before the first release, check the production project: follow "Connecting to Neon for the first
  time" in the [database strategy](../architecture/database-strategy.md).

## Sources

Neon documentation, read in December 2026:
[connection pooling](https://neon.com/docs/connect/connection-pooling),
[secure connections](https://neon.com/docs/connect/connect-securely),
[connection errors](https://neon.com/docs/connect/connection-errors),
[branches](https://neon.com/docs/manage/branches).
