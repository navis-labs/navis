# 0004: Future tenant isolation

**Status:** accepted as requirements. Requirements 1 to 6, 9 and 10 are implemented in
[IAM](../architecture/identity-and-access.md). 7 and 8 apply to the first module that stores content.
[ADR 0006](0006-database-roles.md) decides the database roles.

## Context

NavisLabs will store confidential data for many organizations: messages, meetings, decisions.
Two kinds of leak must be prevented:

1. **Between organizations.** One customer sees another's data.
2. **Within an organization.** A colleague sees something derived from a private message.

The second is easy to overlook. The previous backend computed its memory, context and briefs
for a whole organization, so data derived from one person's mailbox was visible to colleagues.
Adding this protection after data exists means changing every query and every derived record.

This record sets requirements for every module that has tenant tables.

## Requirements

**Between organizations**

1. Every tenant table has a non-null `organization_id`.
2. Every repository method for tenant data requires an access context naming the caller and the
   organization. No method can be called without one.
3. PostgreSQL row-level security is enabled **and forced** on every tenant table, as a second
   barrier behind the application's own filter.
4. With no organization set, queries return no rows. They never return all rows.
5. The organization is set per transaction (`SET LOCAL`), so it cannot leak through Neon's pooler,
   where clients share server connections.
6. The application connects with a role that neither owns the tables nor bypasses row-level
   security. Migrations use a separate role.

**Within an organization**

7. Every content record stores its owner, its visibility and the permissions of its source. A
   record without this information is rejected, not treated as public.
8. Derived data is never more visible than its most restricted source.

**Verification**

9. Every tenant table has a test with two organizations, including direct SQL as the
   application role with no organization set.
10. A test fails if a tenant table exists without forced row-level security.

## Known difficulties

- **Login happens before an organization is chosen.** Listing a user's organizations needs a
  narrow, separately tested path.
- **Background work spans organizations.** It must select an organization for each unit of
  work, not use a role that bypasses isolation.
- **Neon's default roles are too powerful.** Roles created in the Neon console or API can bypass
  row-level security. Create the application role with SQL, and test that it cannot.
- **Constraints can reveal existence.** PostgreSQL enforces unique and foreign keys across all
  rows regardless of row-level security, so uniqueness must include `organization_id`.

## What the foundation already provides

- Services control transactions, and the platform already applies settings at the start of each
  one in a way that is tested through a pooler. The organization can be set the same way.
- Migrations and the application connect separately, so they can use different roles.
- One session per request prevents sharing of state between callers.

None of this is tenant isolation. Until the requirements above are implemented and tested, the
system must hold no customer data. That includes a passing run of the integration tests on Neon.
