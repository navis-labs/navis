# System overview

## What exists today

One process, `navis-api`, serves HTTP and talks to one PostgreSQL database.

```
client ──HTTP──▶ navis-api ──▶ Neon pooled endpoint ──┐
                                                     ├──▶ PostgreSQL 18
release step ──▶ alembic ────▶ Neon direct endpoint ──┘
```

Development and integration tests use Neon as well. When self-hosting, any PostgreSQL 18 takes its
place. See
[database strategy](database-strategy.md).

The server has three packages:

- `navis.app` is the **composition root**. It assembles the application and is the only
  package that may import everything else.
- `navis.platform` is **shared infrastructure**: configuration, logging, database access,
  errors, middleware and health. It knows nothing about business concepts.
- `navis.iam` sits between them and is the first product module: [identity and
  access](identity-and-access.md). `navis.app` installs its endpoints.

Two commands run it: `navis-api`, and `navis-admin` for
[the first owner](../operations/configuration.md#the-first-owner).

People and agents use the server through [clients](clients.md) in `packages/`: a Python SDK, and the command `navis`,
which is also a local MCP server. They are separate packages without access to the database or the server's code.

## How the process starts

1. `navis-api` runs `navis.app.server:main`.
2. `load_settings()` reads and validates the environment. If anything is wrong, the process
   prints every problem and exits with code 1.
3. Logging is configured.
4. Uvicorn calls `create_app(settings)`, which builds the application without any I/O or global
   state, so tests can create many independent applications.
5. The lifespan creates the connection pool and checks the database. If the database is
   down, the application still starts and reports itself as not ready.

On SIGTERM, the server stops accepting connections, waits up to
`NAVIS_SHUTDOWN_TIMEOUT_SECONDS` for running requests, and closes the pool.

Each `navis-api` is a single process that uses one CPU core. To scale, run more of them behind a load
balancer. They share nothing but the database.

## How a request flows

```
RequestContextMiddleware   assigns IDs, logs the request
└─ CORSMiddleware          only when origins are configured
   └─ UnhandledErrorMiddleware   unexpected exception → logged, safe 500
      └─ BodyLimitMiddleware     too large → 413
         └─ exception handlers   expected errors → Problem Details
            └─ endpoint
```

The order matters. Request context is outermost, so every response has a request ID. CORS
wraps error handling, so browsers can read error responses.

## `platform.config`: settings

Owns every configuration value. `Settings(...)` uses only its arguments.
`load_settings()` is the only code that reads the environment, and it rejects unknown
`NAVIS_*` names so that a typo cannot silently fall back to a default.

Error messages name the variable but never include its value. See
[configuration](../operations/configuration.md).

## `platform.logging`: structured logs

Writes one JSON object per line to standard output. All logs, including those from
libraries, go through the same pipeline.

| Field | Meaning |
|---|---|
| `timestamp` | UTC, ISO 8601 |
| `severity` | `debug`, `info`, `warning`, `error` or `critical` |
| `message` | Event name, for example `request_completed` |
| `service`, `environment` | From configuration |
| `logger` | Python module that wrote the line |
| `request_id`, `correlation_id` | Present while handling a request |
| `principal_id`, `authenticated_by` | The human or agent who was authenticated, and the ID of their credential. A login session has none |
| `organization_id` | The organization that the path names, also if access was refused |
| `exception` | Bounded exception chain: types, SQLSTATE codes and source locations |

```python
from navis.platform.logging import get_logger

logger = get_logger(__name__)
logger.info("import_finished", rows=120)
```

So the log tells who read what, while the
[security events](identity-and-access.md#organizations-and-members) tell who changed what.

Use a fixed event name and put reviewed, non-sensitive measurements in fields. Never put
customer content, request bodies, arbitrary URLs or SQL in an event.

**Redaction** is the last step before output. It removes values stored under sensitive keys
(`password`, `access_token`, `session_id`, `cookie` and similar) and scrubs known shapes from
text: URLs with credentials, authorization and cookie headers, `name=value` secrets and the row
values PostgreSQL puts in `DETAIL`. Numbers of tokens, such as `max_tokens`, are kept. Circular
and very deep structures are cut off. It is a safety net, not permission to log sensitive data: it
cannot recognise customer content. Exception diagnostics therefore exclude messages, SQL,
source lines and local variables entirely. They retain at most eight exceptions and twenty
source locations per exception, with PostgreSQL SQLSTATE codes and operating system `errno`
values where available.

Library messages become `library_log`, with logger, severity, context, the `source` line that
logged them and safe exception metadata. Alembic's migration progress is the one exception: it
names only our own revisions, so it is kept. SQLAlchemy, Authlib and the HTTP clients are also limited to
warnings. Startup replaces existing log handlers and routes library loggers through this pipeline; do not install independent handlers
or exporters afterwards. An error tracker needs the same allowlisted metadata contract;
calling the regex redactor on arbitrary text is insufficient. Uvicorn access logging stays off.

## `platform.middleware`: request handling

| Middleware | Job |
|---|---|
| `RequestContextMiddleware` | Assigns IDs and logs a route template, never a raw path or query. Unmatched routes use `<unmatched>`; unknown methods use `OTHER`. Successful health probes are logged at debug level |
| `UnhandledErrorMiddleware` | Logs an unexpected exception with its request ID and returns a generic 500 |
| `BodyLimitMiddleware` | Rejects bodies over `NAVIS_MAX_REQUEST_BODY_BYTES`, including chunked bodies that declare no length |

Two IDs are returned on every response:

- `X-Request-ID` identifies this one request. It is always generated by the server, so it
  cannot be forged.
- `X-Correlation-ID` links work across services. A caller may supply it (up to 128 letters,
  digits, `.`, `_` or `-`). Otherwise it equals the request ID.

FastAPI and Starlette have built-in versions of the last two. They run outside all other
middleware, so their responses would have no request ID and would break the error contract.

## `platform.errors`: error contract

Every error uses [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) Problem Details, with
the media type `application/problem+json`:

```json
{
  "type": "about:blank",
  "title": "Unprocessable Content",
  "status": 422,
  "detail": "The request is invalid. See errors for the affected fields.",
  "code": "validation_error",
  "request_id": "0f6c2f0e-6f0f-4a58-9f0e-3d8a5c1f7b11",
  "errors": [
    {"location": ["body", "size"], "code": "int_parsing", "message": "Input must be a valid integer."}
  ]
}
```

- Clients should branch on `code`, which is stable. `detail` is for people.
- `errors` appears only for validation errors and lists at most 100. Messages come from a static
  catalog; unknown validation codes become `invalid_value`. Rejected values and custom validator
  messages are never echoed. Locations keep the names that the OpenAPI document declares, at any
  depth, and bounded numeric indexes. Other names, such as dictionary keys chosen by the client,
  become `<field>`. Locations are limited to twenty parts.
- Unexpected errors always return `internal_server_error` with no further information. The
  diagnostic metadata is in the logs under the same `request_id`.

| Source | Status | `code` |
|---|---|---|
| `AppError` subclass | Its `status` | Its `code` |
| Invalid request | 422 | `validation_error` |
| `HTTPException` | Its status | The status name, such as `not_found`. A non-standard status uses the name of its class: 499 is `bad_request` |
| No database connection, or no answer from it | 503 | `service_unavailable` |
| Body too large | 413 | `content_too_large` |
| Anything else | 500 | `internal_server_error` |

`HTTPException` details are returned for 4xx responses. For 5xx they are hidden and logged as
`request_failed`.

To add an error to a module, subclass `AppError`:

```python
class ProjectArchivedError(AppError):
    status = HTTPStatus.CONFLICT
    code = "project_archived"


raise ProjectArchivedError("This project is archived.") from error
```

The text is sent to the client. The cause after `from` is only logged, and only for 5xx.

Database access is described in [database strategy](database-strategy.md), and the probes in
[health and readiness](../operations/health-and-readiness.md).

## Intentionally deferred

| Deferred | Until |
|---|---|
| Sending invitations by email | An email service is chosen. Until then, people pass on the link |
| Background jobs and events | Phase 4, when signals are ingested |

Redis, OpenTelemetry and Docker are deferred too: see [ADR 0002](../adr/0002-technology-stack.md#deferred).
