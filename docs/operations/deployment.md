# Deployment

How to install, upgrade, back up and repair a server. The variables are described in
[configuration](configuration.md), and the reasons for the roles in [ADR 0006](../adr/0006-database-roles.md).

## Choose who can use it

| | Without a login provider | With your own login provider | NavisLabs Cloud |
|---|---|---|---|
| Humans | **One owner** | Everyone whom the provider knows | Everyone whom the provider knows |
| Organizations | **One** | Any number | Any number |
| Agents | Any number | Any number | Any number |
| First owner | `navis-admin bootstrap` | Someone logs in, and [their ID](#with-a-login-provider) is allowed to create organizations | The same |
| `NAVIS_DEPLOYMENT_MODE` | `self-hosted` | `self-hosted` | `cloud`, which turns off `navis-admin` |
| PostgreSQL 18 | Any | Any | Neon |

The provider can be any that speaks [OpenID Connect](configuration.md#login), including one that you host. Nothing
needs an account at NavisLabs, and the server contacts nobody but PostgreSQL and that provider.

## 1. Create the database and its roles

Once, as an administrator, in `psql`. Every migration grants privileges to `navis_runtime` and
`navis_operator`, so both must exist even where nobody uses `navis-admin`.

```sql
CREATE DATABASE navis;
\connect navis
CREATE ROLE navis_runtime NOLOGIN;
CREATE ROLE navis_api_1 LOGIN PASSWORD '<generated>';
GRANT navis_runtime TO navis_api_1 WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
CREATE ROLE navis_operator NOLOGIN;
CREATE ROLE navis_migrator LOGIN PASSWORD '<generated>';
GRANT navis_migrator TO CURRENT_USER WITH SET TRUE; -- or ALTER SCHEMA fails without a superuser
REVOKE ALL ON DATABASE navis FROM PUBLIC;
GRANT CONNECT ON DATABASE navis TO navis_runtime, navis_operator, navis_migrator;
ALTER SCHEMA public OWNER TO navis_migrator;
```

Only without a login provider, also:

```sql
CREATE ROLE navis_operator_1 LOGIN PASSWORD '<generated>';
GRANT navis_operator TO navis_operator_1 WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
```

| Where | Differences |
|---|---|
| Self-hosted | Set passwords with `\password` instead, which sends no plain text. Also revoke `CONNECT` from `PUBLIC` on the server's other databases. Allow the logins in `pg_hba.conf` with `scram-sha-256` over `hostssl` |
| Neon | Use SQL and not the console, whose roles get `BYPASSRLS`. Passwords are accepted only as plain text: keep them out of the shell history. Skip `CREATE DATABASE` if the console has created it. Branches copy roles with their passwords, so make the production branch a protected one, and turn off compute suspension |

In a database that was already migrated by another role, `navis_migrator` must also become the owner of the
tables, functions and `alembic_version`. No test covers that. Rehearse it on a copy.

## 2. Configure

Three jobs, and each gets only its own secrets:

| Job | Variables |
|---|---|
| Server, `navis-api` | `NAVIS_DATABASE_URL` with `navis_api_1` |
| Migration, `alembic` | The same, and `NAVIS_DIRECT_DATABASE_URL` with `navis_migrator` |
| Operator, `navis-admin` | The same as the server, and `NAVIS_OPERATOR_DATABASE_URL` with `navis_operator_1` |

```bash
# Self-hosted. On Neon, leave out the provider and the budget, and set the mode to cloud on NavisLabs Cloud.
NAVIS_ENVIRONMENT=production
NAVIS_DEPLOYMENT_MODE=self-hosted
NAVIS_DATABASE_PROVIDER=postgresql
NAVIS_DATABASE_CONNECTION_BUDGET=90
NAVIS_DATABASE_URL=postgresql://navis_api_1:<password>@db.internal/navis?sslmode=verify-full&sslrootcert=/etc/navis/ca.crt
```

The process lists every mistake and stops. Keep secrets in the platform's secret store.

## 3. Install, migrate and start

From a checkout of the release:

```bash
uv sync --locked --no-dev
uv run --no-sync alembic upgrade head      # with the variables of the migration
uv run --no-sync alembic current           # must print the revision and "(head)"
uv run --no-sync navis-api                 # with the variables of the server
curl --fail http://127.0.0.1:8000/health/ready
```

Always migrate before the new version starts. Readiness proves that the database answers and that its login is
safe, **not that the schema is current**: that is what `alembic current` is for.

Put a proxy in front before anyone else can reach the server. The application does not do these itself:

| The proxy must | Why |
|---|---|
| Terminate TLS and set `Strict-Transport-Security` | Session cookies are sent only over HTTPS |
| Limit `/v1/auth/*` to about 10 requests a minute for each client address | Every started login stores a row for 10 minutes |
| Limit everything else to about 20 requests a second for each client address, and concurrent requests in total | Refusing a wrong credential still costs a database transaction. Guessing one is hopeless: they have 256 random bits |
| Hide `/health/*` from the outside | They need no authentication |
| Limit the size of headers, and the time for sending a request and for an answer | The server itself has no limit for a whole request |
| Log client addresses, but never `Authorization`, `Cookie` or query strings | The server's log has request IDs and [who asked](../architecture/system-overview.md#platformlogging-structured-logs), but no addresses |

To stop, send SIGTERM and wait for `NAVIS_SHUTDOWN_TIMEOUT_SECONDS`. Everything is in PostgreSQL, so a restart loses
nothing and ends no session.

## 4. Create the first owner

### Without a login provider

```bash
navis-admin bootstrap --name "Priya Raman" --organization "Workshop"   # with the variables of the operator
uv tool install ./packages/cli                                         # on your computer, from a checkout
navis login --server https://navis.example.com                         # asks for the credential
navis whoami
```

It works once. A lost, stolen or expired credential is replaced with `navis-admin recover-owner`. Take
`NAVIS_OPERATOR_DATABASE_URL` away afterwards. More in [configuration](configuration.md#the-first-owner).

This server has one human for good: every other human needs a login provider.

### With a login provider

1. Register a client with the provider, set the [login variables](configuration.md#login) and restart.
2. Open `/v1/auth/login` in a browser, log in, and read your ID from `/v1/me`.
3. Set `NAVIS_ORGANIZATION_CREATORS` to that ID and restart. You can now create an organization with
   `POST /v1/organizations`, and invite others. **There is no web interface yet**, so these are requests of a frontend
   of your own.
4. Create a credential for the command line with `POST /v1/organizations/{organization_id}/credentials`.

A server that was bootstrapped first can change over later. The owner from `bootstrap` never gets a login, because
nobody is recognized by name or email. So invite yourself, with your address at the provider, using the bootstrap
credential. Log in, accept the invitation, and transfer the ownership to your new account.

### Test the login with your real provider

The automated tests use a provider of their own, so do this once for each provider, before others use it:

1. Log in. `/v1/me` must show the right name. "Unnamed" means that the provider keeps names out of the ID token.
2. Log out and in again. The ID must be the same.
3. Start a login and cancel it at the provider. The answer must be 400 `invalid_login`, and `/v1/me` must be 401.
4. Open the address of a finished callback again. The answer must be 400.
5. Invite a second account by email and accept with it. If the answer is 403 `verified_email_required`, the provider
   does not send `email_verified`: invite by user ID instead.
6. Disable the second account in SQL, [as below](#when-something-went-wrong). Its next request must be 401.

### Test the command line on macOS

The tests never touch a real keychain. Once, on a Mac:

1. `navis login --server <URL>`, then open Keychain Access and search for `navis`. There must be one entry, and
   `~/.config/navis/credential` must not exist.
2. `navis whoami` in a new terminal must work.
3. `navis renew`, then `navis whoami`. There must still be one entry.
4. `navis logout`. The entry must be gone.

## Upgrades

1. Take a backup, or on Neon note the time.
2. Read the SQL: `alembic upgrade <current>:head --sql`.
3. Run `alembic upgrade head`, then `alembic current`.
4. Replace the processes one by one. Migrations stay compatible with the version before.

| If | Then |
|---|---|
| A migration fails | Its revision is rolled back, and earlier ones stay. The old version keeps running. Remove the cause and run it again: it continues where it stopped |
| It says "lock timeout" | Something used the table for over 5 seconds. Run it again at a quieter time |
| It says that a role does not exist | Create both groups [as above](#1-create-the-database-and-its-roles) and run it again |
| The new version misbehaves | Start the old version again, on the new schema. Do not downgrade the schema |
| A schema must be downgraded | `alembic downgrade <revision>`. It **deletes** what the newer tables hold, and refuses if that would hide recorded history or give someone back access that they lost. Then restore a backup instead |

## Backups

Backups contain names, email addresses of open invitations, and digests of credentials, but no usable credential.
Row-level security applies to every role of the application, so the backup needs a login of its own:

```sql
CREATE ROLE navis_backup LOGIN BYPASSRLS PASSWORD '<generated>';
GRANT CONNECT ON DATABASE navis TO navis_backup;
GRANT pg_read_all_data TO navis_backup;
```

```bash
pg_dump --format=custom --file=navis.dump "<URL with navis_backup>"
```

Restore into an **empty** database, as an administrator, after creating the roles of step 1. They belong to the
server and not to the database, so a dump does not contain them:

```bash
pg_restore --exit-on-error --clean --if-exists --dbname="<URL of the administrator>" navis.dump
```

Then run `alembic current` and start the server. **A restored backup also restores old access:** whatever was revoked,
suspended or removed since then works again. Repeat those changes before you let anyone in, or revoke everything:

```sql
UPDATE principals SET session_epoch = session_epoch + 1; -- ends all sessions and credentials
```

Rehearse a restore before the first customer, and then regularly. On Neon, use its restore to a point in time for
the same purpose, set its history to what you can afford to lose, and keep a dump outside Neon.

## When something went wrong

These need a login that bypasses row-level security: a superuser, or on Neon `neondb_owner`. With any other, a
statement changes nothing and reports success, so **check the row count**.

```sql
-- Someone's account was taken over: ends every session and credential, and those of agents that they issued.
UPDATE principals SET status = 'disabled' WHERE id = '<id>';
-- An organization must stop. Undone by 'active'.
UPDATE organizations SET status = 'suspended' WHERE id = '<id>';
-- Who changed what, newest first. No endpoint shows this yet.
SELECT occurred_at, action, actor_id, target_id, authenticated_by, operator_login, request_id, changes
FROM security_events WHERE organization_id = '<id>' ORDER BY id DESC LIMIT 100;
```

A leaked token contains the ID of its credential, after `navis_human_` or `navis_agent_`. Search the server's log for
that ID, written with dashes, in `authenticated_by` to see what it was used for, reading included.

| Secret that leaked | Do |
|---|---|
| A credential of a human | `navis revoke`, or disable the account |
| A credential of an agent | `DELETE …/agents/{agent_id}/credentials/{credential_id}` |
| The password of `navis_api_1` | Create `navis_api_2` with the same membership, change the secret, restart, then drop `navis_api_1`. Whoever has it can read every organization |
| The password of `navis_operator_1` | Drop the role, and run `recover-owner` with a new one |
| The provider's client secret | Replace it at the provider and in the configuration |
