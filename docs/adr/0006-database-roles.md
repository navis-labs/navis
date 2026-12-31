# 0006: Separate database roles for requests and migrations

**Status:** accepted, December 2026. The integration tests provision and use all of these roles.
**None exists in development, staging or production yet**, so those are not ready to serve requests.

## Context

[ADR 0004](0004-future-tenant-isolation.md) requires forced row-level security. PostgreSQL ignores it
for superusers and for roles with `BYPASSRLS`. Neon's default role `neondb_owner` has `BYPASSRLS`, and
connecting with it would silently ignore every policy.

## Decision

| Role | Kind | Used by | Has |
|---|---|---|---|
| `navis_migrator` | `LOGIN` | Alembic | Ownership of the schema and its tables. No `BYPASSRLS` |
| `navis_runtime` | `NOLOGIN` group | Nobody directly | The privileges that requests need |
| `navis_api_<n>` | `LOGIN` | The application | Membership of `navis_runtime`, and nothing else |
| `navis_operator` | `NOLOGIN` group | Nobody directly | What `navis-admin` needs: create one owner and organization once, and replace that owner's credentials |
| `navis_operator_<n>` | `LOGIN` | `navis-admin`, when self-hosting | Membership of `navis_operator`, and nothing else |

1. **The application's login cannot weaken isolation.** Neither it nor its group owns an object, has
   `SUPERUSER`, `BYPASSRLS`, `CREATEROLE`, `CREATEDB` or `REPLICATION`, may create objects, or may
   `TRUNCATE`, which ignores row-level security.
2. **Privileges belong to the group,** so that a login can be replaced without touching any grant.
3. **An administrator creates the roles with SQL, not Alembic.** Roles belong to the whole server, and
   migrations are in Git, where passwords must never be.
4. **The migration role has no `BYPASSRLS` either.** Otherwise the views and `SECURITY DEFINER`
   functions that it owns would ignore isolation, and data migrations would behave differently on Neon
   and when self-hosted.

## Limits

This protects against a query that forgets its filter, **provided that the server sets the right
organization**. It does not protect against someone who can run SQL of their own as the application's
login: they could set any organization, and change the login's password.

Views on tenant tables need `security_invoker`. Each `SECURITY DEFINER` function needs its own review.

## Consequences

The [deployment guide](../operations/deployment.md#1-create-the-database-and-its-roles) has the statements that create
the roles, and how to replace a login.

**Grants:** the migration that creates a tenant table also enables and forces row-level security, adds
the policy and grants `navis_runtime` only the operations that requests perform. Do not use
`ALTER DEFAULT PRIVILEGES`: a table without a grant fails at once, while one with a default grant and no
policy goes unnoticed.

**Check at runtime:** readiness and every IAM transaction ask PostgreSQL about the login and all roles that
it belongs to. They fail if any of them has one of the attributes above, owns an object or is predefined
(`pg_*`). This needs no extra round trip, and also notices a role that changes while connections are open.
It applies in every environment, so development needs these roles too.

## Data migrations and backups

Forced row-level security also applies to `navis_migrator`. With no organization set, its `UPDATE`
**changes no rows and reports success**. A data migration must therefore start with
`SET LOCAL row_security = off`, which turns this into an error and bypasses nothing, or set one
organization at a time.

`pg_dump` fails without `BYPASSRLS`, so [backups](../operations/deployment.md#backups) need a login of their own.

## Alternatives

- **One login with privileges of its own.** Replacing it would mean repeating every grant.
- **A powerful login that uses `SET ROLE`.** `RESET ROLE` undoes it, and Neon's pooler does not keep
  session state.

## Sources

Neon documentation, read in December 2026: [roles](https://neon.com/docs/manage/roles),
[protected branches](https://neon.com/docs/guides/protected-branches).
