# Configuration

All configuration comes from environment variables. They are read once, at startup. If any is
missing, invalid or unknown, the process lists every problem and exits with code 1. Values are
never printed.

An empty variable counts as not set. For local development, `.env` in the working directory supplies
the variables if `NAVIS_ENVIRONMENT` is not set. Hosted processes set it, so they never read a file.

## Application

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_ENVIRONMENT` | **required** | `development`, `test` or `production`. Hosted environments, including staging, use `production` |
| `NAVIS_SERVICE_NAME` | `navis-api` | Name in logs and in PostgreSQL's connection list |
| `NAVIS_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |

## HTTP server

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_HOST` | `127.0.0.1` | Address to listen on. Hosted environments usually need `0.0.0.0` |
| `NAVIS_PORT` | `8000` | Port to listen on |
| `NAVIS_RELOAD` | `false` | Restart when code changes. Development only |
| `NAVIS_SHUTDOWN_TIMEOUT_SECONDS` | `20` | How long running requests may take to finish after SIGTERM. Keep it below the platform's kill timeout |

## HTTP behaviour

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_DOCS_ENABLED` | `false` | Serve `/docs` and `/openapi.json`. Not allowed in production |
| `NAVIS_CORS_ALLOWED_ORIGINS` | none | Comma-separated browser origins, such as `https://app.example.com`. Wildcards, paths and trailing slashes are rejected. Case and default ports are normalized to what browsers send |
| `NAVIS_CORS_ALLOW_CREDENTIALS` | `false` | Let browsers send cookies from those origins |
| `NAVIS_MAX_REQUEST_BODY_BYTES` | `1048576` | Largest accepted request body |

## Login

For any OpenID Connect provider that supports the authorization code flow and signs ID tokens with RS256,
PS256 or ES256. See [how login works](../architecture/identity-and-access.md#login). Set all of
the required ones, or none to run without login.

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_OIDC_ISSUER` | none, **required for login** | The provider's issuer, exactly as in its discovery document, including any trailing slash. **Never change it once people have logged in:** they are known by issuer and subject, and would become new people |
| `NAVIS_OIDC_CLIENT_ID` | none, **required for login** | The client registered with the provider |
| `NAVIS_OIDC_CLIENT_SECRET` | none | Leave empty for a public client. **Secret** |
| `NAVIS_OIDC_REDIRECT_URI` | none, **required for login** | The public URL of this API, ending with `/v1/auth/callback`. Register the same URL with the provider |
| `NAVIS_LOGIN_SUCCESS_URL` | none, **required for login** | Where the browser goes after login |
| `NAVIS_SESSION_IDLE_TIMEOUT_SECONDS` | `28800` (8 hours) | A session ends after this time without a request, or up to a tenth sooner |
| `NAVIS_SESSION_ABSOLUTE_TIMEOUT_SECONDS` | `604800` (7 days) | A session ends after this time in any case. At most 30 days |

Production accepts only `https` URLs. Elsewhere, `http` works on the same machine.

A frontend on another origin must be on the same site as the API, for example `app.example.com` and
`api.example.com`. It also needs `NAVIS_CORS_ALLOWED_ORIGINS` and `NAVIS_CORS_ALLOW_CREDENTIALS=true`.
Without them, it can neither read `/v1/me` nor log out.

## Deployment

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_DEPLOYMENT_MODE` | `self-hosted` | `cloud` turns off [`navis-admin`](#the-first-owner). Set it on NavisLabs Cloud |

## Organizations

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_ORGANIZATION_CREATORS` | none | Who may create organizations: `everyone` who can log in, or comma-separated IDs of humans. Empty means nobody |
| `NAVIS_INVITATION_LIFETIME_SECONDS` | `604800` (7 days) | How long a new invitation can be accepted: 5 minutes to 30 days |

Whoever logs in first gets no special rights: read their ID from `/v1/me`, set it here and restart. Without a
login provider, use [`navis-admin`](#the-first-owner). There is no limit on how many organizations one human
creates, so consider who can log in before using `everyone`.

## Database

| Variable | Default | Meaning |
|---|---|---|
| `NAVIS_DATABASE_PROVIDER` | `neon` | `neon`, or `postgresql` to self-host with any PostgreSQL 18. Only matters in production |
| `NAVIS_DATABASE_URL` | **required** | Used by the application. On Neon, the **pooled** endpoint. **Secret** |
| `NAVIS_DIRECT_DATABASE_URL` | none | Used by migrations, which fail without it. On Neon, the **direct** endpoint. The application does not need it. **Secret** |
| `NAVIS_OPERATOR_DATABASE_URL` | none | Used by [`navis-admin`](#the-first-owner), with a login that belongs to `navis_operator`. Never give it to the application. Not allowed in cloud mode. **Secret** |
| `NAVIS_DATABASE_POOL_SIZE` | `10` | Connections kept open per process. At most 20, because Neon already pools |
| `NAVIS_DATABASE_MAX_OVERFLOW` | `0` | Extra connections allowed during bursts. Each is closed after one use, so raise the pool size instead for steady load. At most 20 |
| `NAVIS_PROCESS_COUNT` | `1` | How many `navis-api` processes share the database. Count the extra ones that run during a rolling deployment |
| `NAVIS_DATABASE_CONNECTION_BUDGET` | none | Most connections that all processes together may open. The process refuses to start if they could open more. Required when self-hosting in production. See [connection budget](#connection-budget) |
| `NAVIS_DATABASE_POOL_TIMEOUT_SECONDS` | `10` | How long a request waits for a free connection |
| `NAVIS_DATABASE_POOL_RECYCLE_SECONDS` | `240` | Age at which a connection is replaced. Keep it below the Neon compute's suspend time |
| `NAVIS_DATABASE_CONNECT_TIMEOUT_SECONDS` | `10` | How long to wait for a new connection, including the start of a suspended Neon compute |
| `NAVIS_DATABASE_STATEMENT_TIMEOUT_MS` | `30000` | Longest a single statement may run. Does not apply to migrations |
| `NAVIS_DATABASE_HEALTH_TIMEOUT_SECONDS` | `2` | Longest that startup or a readiness probe waits for the database. Opening a connection may take longer and continues |

Special characters in the password must be percent-encoded.

### Rules for database URLs

The format is `postgresql://user:password@host/name?options`. In every environment:

- Only these options are allowed, each at most once: `sslmode`, `sslrootcert`, `sslcert`, `sslkey`,
  `sslcrl` and `channel_binding`. The driver accepts others that redirect the connection, break it on
  Neon's pooler, or, like `autocommit`, turn off transactions.
- The URL must name exactly one host. Lists of hosts and socket directories are rejected.
- A Neon hostname must have the documented format, for example
  `ep-name-123456-pooler.us-east-2.aws.neon.tech`.
- Unless the database is on the same machine (`localhost`, `127.0.0.1` or `::1`), the URL must
  authenticate the server, in one of two ways:
  - `sslmode=require&channel_binding=require`, as provided by the Neon console. **Use this one.**
  - `sslmode=verify-full&sslrootcert=<CA file>`, for example
    `/etc/ssl/certs/ca-certificates.crt` on Debian and Ubuntu. The shortcut
    `sslrootcert=system` does not work by itself with our driver, which bundles its own
    OpenSSL: it also needs `SSL_CERT_FILE` set to that file.
- The runtime URL must use the pooled endpoint and the migration URL the direct one, for the same
  Neon endpoint and database.

The process also refuses to start if `PGHOSTADDR`, `PGOPTIONS` or `PGSERVICE` is set. The driver
reads them itself, with the same effects as the rejected options.

## Additional production rules

With `NAVIS_ENVIRONMENT=production`, the process refuses to start unless:

- both database URLs are Neon endpoints, or `NAVIS_DATABASE_PROVIDER` is `postgresql`.
- `NAVIS_DATABASE_CONNECTION_BUDGET` is set, if `NAVIS_DATABASE_PROVIDER` is `postgresql`.
- `NAVIS_DOCS_ENABLED` and `NAVIS_RELOAD` are `false`.
- every CORS origin uses `https`.

## Tests only

| Variable | Meaning |
|---|---|
| `NEON_TEST_PROJECT_ID` | The empty Neon project in which test branches are created |
| `NEON_API_KEY` | Creates and deletes those branches. Used locally; in CI, the tests never see it |
| `NEON_TEST_BRANCH_ID`, `TEST_DATABASE_URL` | Set only by CI: a branch that is already provisioned, and its direct URL |

The application reads none of them. See [testing](../development/testing.md).

## Self-hosting

NavisLabs Cloud is not needed. Any PostgreSQL 18 works, with or without PgBouncer in front of it. The
[deployment guide](deployment.md) has an example of the configuration and every step.

- For migrations, set `NAVIS_DIRECT_DATABASE_URL` to PostgreSQL itself, with the login of the migration role.
- PgBouncer must use transaction mode, and `verify-full`: it does not support channel binding.

### The first owner

`navis-admin` creates one human who owns one new organization. It needs no login provider, and no connection
to NavisLabs Cloud. Run it where the migrations run, with the same variables plus
`NAVIS_OPERATOR_DATABASE_URL`:

```bash
navis-admin bootstrap --name "Priya Raman" --organization "Workshop"
navis login --server https://navis.example.com    # asks for the credential
```

`navis` is [a separate package](../architecture/clients.md), which each person installs on their computer.

Without a login provider, this owner and this organization are the only ones. For more people,
[use a provider](deployment.md#with-a-login-provider), which can be one that you host.

Add `--shared` for a shared organization, and `--days` (at most 90) to change how long the credential lasts.
It is the only thing on standard output, so on a server that is already running this shows it to nobody:
`navis-admin bootstrap … | navis login --server …`.

- **It works once.** Afterwards it refuses, and it never changes an existing human or organization.
- **If the credential is lost, stolen or expired,** run `navis-admin recover-owner`. It revokes all
  credentials of that owner for that organization and prints a new one. It gives nobody a role: if they were
  suspended, removed or demoted since, it refuses.
- Remove `NAVIS_OPERATOR_DATABASE_URL` when you are done. Whoever has it can become that owner.

### Connection budget

Every process has its own pool, so connections multiply:

```
NAVIS_PROCESS_COUNT x (NAVIS_DATABASE_POOL_SIZE + NAVIS_DATABASE_MAX_OVERFLOW + 1)
```

The last 1 is for readiness checks. PostgreSQL allows 100 connections by default, and 3 of those only
to superusers. Set the budget about 10 below `max_connections`, so that migrations, backups and
administrators can always connect. With a budget of 90 and the default pool, that is 8 processes.

| To run more processes | Example with a budget of 90 |
|---|---|
| Use a smaller pool | `NAVIS_DATABASE_POOL_SIZE=4` allows 18 processes |
| Raise `max_connections` | Each connection costs the server memory |
| Put PgBouncer in front | The budget is then its `max_client_conn` |

The budget is only as true as `NAVIS_PROCESS_COUNT`: a process cannot see the others. If it is wrong
and the server runs out of connections, a migration fails at once with "remaining connection slots are
reserved" and changes nothing. PostgreSQL can also keep room for migrations by itself:

1. Run migrations with a role of their own, and grant the application role only what it needs.
   Run `ALTER SCHEMA public OWNER TO <migration role>`: owning only the database is not enough for a
   reserved connection.
2. Set `reserved_connections = 3` in `postgresql.conf`.
3. Run `GRANT pg_use_reserved_connections TO <migration role>`.

On Neon, the pooled endpoint accepts 10,000 clients and migrations use the direct endpoint, so the
budget is optional.

## Adding a setting

Add the field to `Settings`, to `.env.example` and to this page. A test fails if any of the
three is missing.
