# Database strategy

The system of record is PostgreSQL 18. **NavisLabs Cloud runs it on Neon**, a mandatory decision
recorded in [ADR 0005](../adr/0005-neon-postgresql.md). Self-hosted deployments may use
[any PostgreSQL 18](../operations/deployment.md). No other database engine is used
anywhere. General reasons are in
[ADR 0003](../adr/0003-database-and-transactions.md).

## Connection roles

| Variable | Neon endpoint | Used by |
|---|---|---|
| `NAVIS_DATABASE_URL` | **Pooled** | The application |
| `NAVIS_DIRECT_DATABASE_URL` | **Direct** | Alembic only |

Every environment uses Neon, with its own database and credentials:

| Environment | Database |
|---|---|
| Development | A branch of its own, never the production branch. In a project that also holds production, the branch must be schema only |
| Integration tests | A branch of a separate, empty test project, created for one run and then deleted. See [testing](../development/testing.md) |
| Staging, production | A project each. Its credentials exist only in the hosting platform's secret store |

Settings are checked at startup. Swapped endpoints, two URLs that point at different Neon
databases, and unauthenticated connections are all rejected.

The application does not need the direct URL. Give it only to the migration step.

## Connections

Each process has one `Database` object, which owns one small connection pool. Creating it opens
no connection.

| Behaviour | Why |
|---|---|
| Connections are tested before use | Neon closes connections when it suspends an idle compute. Dead ones are replaced without a restart. The test is the `BEGIN` of the first transaction, so it costs no round trip of its own |
| Connections are replaced after 4 minutes | Neon suspends after 5 idle minutes by default |
| A server that vanishes silently is noticed within about a minute | Operating system defaults take from 15 minutes to over two hours, while the request holds a pooled connection |
| New connections may take 10 seconds | A suspended compute needs a few seconds to start |
| Each transaction sets its own limits | 30 seconds per statement and 60 seconds idle, in UTC. Neon's pooler rejects these as connection options. They are sent together with `BEGIN` |
| Statements are not prepared | Cached plans could fail after a migration |
| Bound values are hidden in errors | They can be customer data |

One process uses at most `NAVIS_DATABASE_POOL_SIZE + NAVIS_DATABASE_MAX_OVERFLOW` connections for
requests, plus one for [readiness checks](../operations/health-and-readiness.md#readiness). This is
multiplied by the number of processes: see
[connection budget](../operations/configuration.md#connection-budget).
Keep these small: Neon already pools. If too many transactions are active at once, the rest wait
inside Neon's pooler. The client gives up on any statement that gets no answer within the
statement timeout plus the pool timeout (40 seconds by default), and the request returns 503. A
transaction that raises its own `statement_timeout` is still cut off at that point.

Cancellation attempts a server cancel for at most 1.5 seconds, then closes the driver connection;
an interrupted connection is never returned for reuse. If the cancel cannot reach PostgreSQL,
its transaction-local statement timeout still bounds server work. Database shutdown has a
two-second cleanup deadline after Uvicorn drains requests: connections still in use may finish
during that time, and then they are closed. Give the hosting platform additional
termination grace beyond the configured request-drain timeout.

### What does not work at runtime

Neon's pooler may run each transaction on a different server connection. The following would
fail or, worse, affect another client:

- `SET` and `RESET`. Use `SET LOCAL` inside a transaction.
- `LISTEN` and `NOTIFY`
- Session advisory locks. Use `pg_advisory_xact_lock`, which ends with the transaction.
- Temporary tables that outlive a transaction, and `WITH HOLD` cursors
- SQL-level `PREPARE`

These may appear to work while traffic is low. The `settings` and `database` fixtures of the
integration tests use the pooled endpoint.

## Sessions and transactions

1. Use one session per request or independent task. Never share one between concurrent tasks.
2. The application service opens the transaction. Repositories use the session they are given
   and never commit.
3. Never call an external service inside an open transaction. It would hold a connection and
   locks for as long as that service takes to answer.

```python
@router.post("/projects")
async def create_project(body: NewProject, session: SessionDep) -> Project:
    return await projects.create(session, body)


# The service owns the transaction:
async def create(session: AsyncSession, new: NewProject) -> Project:
    async with session.begin():  # commits on success, rolls back on any exception
        ...
```

Outside a request:

```python
async with database.session() as session, session.begin():
    ...
```

`SessionDep` never commits. An automatic commit would hide the transaction boundary, and could
fail after the response had already been chosen. The session closes when the endpoint returns,
before the response is sent, and work that was not explicitly committed is discarded.

A closed session cannot be used again: it raises an error. Streaming responses and background
tasks run after the endpoint returns, so they take `DatabaseDep` and open their own session. Read
in short batches, so that a slow client does not hold a connection:

```python
@router.get("/export")
async def export(database: DatabaseDep) -> StreamingResponse:
    async def rows() -> AsyncIterator[str]:
        after = 0
        while True:
            async with database.session() as session:
                batch = await projects.after(session, after, limit=500)
            if not batch:
                return
            for project in batch:
                yield project.model_dump_json() + "\n"
            after = batch[-1].id

    return StreamingResponse(rows(), media_type="application/x-ndjson")
```

### When a commit gets no answer

If the connection is lost during `COMMIT`, nobody can tell whether the work was saved. The request
returns `500`, not `503`, because `503` would suggest that a retry is safe. The log contains
`CommitOutcomeUnknownError`. This is the same with and without a
pooler. An operation that clients may retry must be idempotent, for example by
having a unique key that the client chooses.

## Models

Models inherit from `navis.platform.database.Base`. It names every constraint and index
consistently, so generated migrations are predictable, and it maps `datetime` to
`timestamptz`.

Migrations find models by importing every module under `navis`, so a model cannot be forgotten.
Importing a module must therefore have no side effects, such as opening a connection.

The tables are described in [identity and access](identity-and-access.md).

## Migrations

Alembic is the only way to change the schema. `create_all()` is not used, and the application
never migrates at startup: several processes starting together would race.

| Task | Command (prefix with `uv run`) |
|---|---|
| Apply everything | `alembic upgrade head` |
| Show the current revision | `alembic current` |
| Generate from model changes | `alembic revision --autogenerate -m "add projects"` |
| Check models against migrations | `alembic check` |
| Print SQL without running it | `alembic upgrade head --sql` |
| Undo one revision | `alembic downgrade -1` |

Safety built into `migrations/env.py`:

- It uses `NAVIS_DIRECT_DATABASE_URL` and nothing else. If that is missing, it stops.
- A migration waits at most 5 seconds for a table lock, then fails. Waiting longer would block
  every query queued behind it. Run it again at a quieter time.
- Only one migration can run at a time. A second one fails immediately.
- Each revision has its own transaction. If one fails, it is rolled back, and earlier ones
  stay applied.

### Writing a migration

1. Review generated code. Autogenerate misses renames and some constraint changes.
2. Keep every revision compatible with the version of the application that is already
   running. Add first, deploy, backfill separately, and remove in a later release.
3. Keep one linear history. If two branches both add a revision, rebase the later one.
4. Keep hand-written revision IDs within 32 characters, the width of Alembic's column.

Upgrades, failed migrations and backups in production are in the
[deployment guide](../operations/deployment.md#upgrades).

## Connecting to Neon for the first time

Do this for each new Neon database. It proves both endpoints without changing any data:

1. Copy both connection strings from the Neon console into `.env.production`, which Git ignores.
   Keep `sslmode=require&channel_binding=require` as given.

   ```bash
   NAVIS_ENVIRONMENT=production
   NAVIS_DATABASE_URL=<the string with -pooler in the hostname>
   NAVIS_DIRECT_DATABASE_URL=<the string without it>
   ```
2. Check the direct endpoint. On a new database this prints no revision:

   ```bash
   uv run --env-file .env.production alembic current
   ```
3. Check the pooled endpoint. `/health/ready` must return 200:

   ```bash
   uv run --env-file .env.production navis-api
   curl -i http://127.0.0.1:8000/health/ready
   ```
4. Delete the file, and keep the values in the hosting platform's secret store.
