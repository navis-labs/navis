# 0002: Technology stack

**Status:** accepted, December 2026

## Decision

Exact versions are in `uv.lock`.

| Choice | Why |
|---|---|
| Python 3.14 | Security support until October 2030. Python 3.11 support ends in October 2027, and several of our dependencies already require at least that version |
| FastAPI and Uvicorn | Typed endpoints and a generated API description |
| Pydantic and pydantic-settings | One validation model for requests and configuration |
| PostgreSQL 18, hosted by Neon in production | Decided in [ADR 0005](0005-neon-postgresql.md). Transactions, constraints, row-level security and vector search (through an extension) in one system |
| SQLAlchemy 2 (async) and Alembic | Mature data access, with reviewable migrations |
| psycopg 3 | One driver for both the async application and synchronous migrations, so both use the same URL |
| Authlib, joserfc and httpx2 | Login with OpenID Connect without writing our own token verification (added December 2026). Authlib deprecates the original httpx in favour of httpx2, which Pydantic maintains |
| keyring and mcp, in the command line only | The system's own store for credentials, and the official implementation of the Model Context Protocol. The server installs neither (added December 2026) |
| structlog | Structured events and context, on top of standard logging |
| uv | Locks every dependency with hashes, and installs Python |
| Ruff, Pyright (strict), pytest, import-linter | Fast checks for style, types, behaviour and boundaries |

## Deferred

A dependency is added when a feature needs it.

| Deferred | Reason |
|---|---|
| Redis, Celery | Nothing uses a cache or a background job yet. The first use is expected to be login rate limiting |
| OpenTelemetry | Request IDs in logs are enough while a request stays in one process. Revisit when signals are ingested in the background |
| Docker | The founder decided it is not needed yet. Development uses Neon, so nothing needs a container. Revisit when choosing a hosting environment |

FastAPI itself depends on `opentelemetry-api`, so that package is in the lock file. It only
defines interfaces. FastAPI's use of it is switched off in `navis/app/factory.py`.

## Alternatives

- **asyncpg** is faster in benchmarks, but migrations would need a second driver or an async
  workaround. Driver speed is not our bottleneck.
- **Python 3.13** stopped receiving regular bug fixes in October 2026.
- **pip-audit** for vulnerabilities. `uv audit` does the same without another dependency. It is
  still marked experimental, so CI pins the uv version.

## Consequences

- Contributors need a Neon development database, but no local PostgreSQL or PgBouncer.
- Without a container image, the deployable artifact is not defined yet. That must be settled
  before the first hosted environment.
