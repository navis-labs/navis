# Identity and access

`navis.iam` owns login, identities, organizations, memberships, agents and authorization. Other modules import only
`navis.iam.api`. The first login creates a person, who belongs to no organization. The same code serves self-hosted
installations and NavisLabs Cloud, and depends on no identity provider or hosted service.

## Model

| Table | Meaning |
|---|---|
| `principals` | Anyone who can act: a human or an agent. The ID never changes |
| `human_identities` | A human principal, with a display name from the first login |
| `external_identities` | Which human a login provider's issuer and subject stand for. One per human |
| `login_attempts` | Logins that were sent to the provider and have not returned. They last 10 minutes |
| `browser_sessions` | Humans who are logged in |
| `organizations` | A personal or shared workspace. Both follow the same rules |
| `memberships` | A human's role in one organization: owner, admin or member |
| `invitations` | Offers of membership that nobody has accepted yet |
| `agents` | An agent principal, which one organization owns, and what it is allowed |
| `agent_credentials` | What agents authenticate with, as digests. The rows stay after expiry and revocation |
| `human_credentials` | What humans authenticate with outside a browser, as digests |
| `deployment` | The owner and organization that an operator created without a login. At most one row |
| `security_events` | Who made which privileged change, and when |

| Role | May |
|---|---|
| Member | Read the organization, its members and its agents |
| Admin | Also rename the organization, invite members and admins, change, suspend or remove members who are not owners, and manage agents and their credentials |
| Owner | Also change owners and appoint them. An organization keeps at least one owner who can act |

## Login

| Endpoint | Does |
|---|---|
| `GET /v1/auth/login` | Sends the browser to the configured OpenID Connect provider |
| `GET /v1/auth/callback` | Receives it back, starts a session and sends it to `NAVIS_LOGIN_SUCCESS_URL` |
| `POST /v1/auth/logout` | Ends the session. Can be repeated |
| `GET /v1/identity` | Returns who sent the request, human or agent, [in one form for all](clients.md#one-identity-contract) |
| `GET /v1/me` | Returns the ID and display name of the human, and what their credential allows if they sent one |

1. Login creates a random state, nonce and browser secret. The secret goes into a cookie and is also the PKCE
   verifier. The database keeps the nonce, and digests of the state and the secret.
2. The callback deletes the attempt that matches both the state and the cookie, so each works once and only in the
   browser that started it.
3. With no transaction open, the server exchanges the code and verifies the ID token: signature, algorithm, issuer,
   audience, times and nonce. Then it forgets the provider's tokens.
4. One transaction finds or creates the human, refuses a disabled one, and stores the session. Two first logins of
   the same person wait for each other.

A human is known by issuer and subject. **An email address never identifies or links anyone.** If the provider
confirms it (`email_verified` is exactly `true`), the session keeps a digest of it, only to recognize the recipient
of an [invitation](#invitations). A digest hides an address from a reader, but not from someone who guesses it. A
disabled human cannot log in, and existing sessions stop working at the next request. **They stay ended if the
human is enabled again:** a database trigger advances the human's `session_epoch` at every change of status, and a
session works only with the epoch of its login.

The cookie holds a random token, and the database its digest. Requests that can change something must come from the
API's own origin or from one that CORS allows to send cookies. ID tokens are not accepted. Logout ends the session
here, not at the provider.

Provider metadata and keys are cached for an hour, and reloaded when a token names an unknown key. If the provider
is down, new logins fail with 503 and existing sessions continue.

The automated tests use a provider of their own, so
[test yours by hand](../operations/deployment.md#test-the-login-with-your-real-provider) before others log in. Some
providers put the name only in their userinfo endpoint, which is not read: those humans are "Unnamed".

## Organizations and members

| Endpoint | Does | Requires |
|---|---|---|
| `POST /v1/organizations` | Creates one. The caller becomes its owner | `NAVIS_ORGANIZATION_CREATORS` |
| `GET /v1/organizations` | Lists those that the caller can enter | A session, or a credential for its own |
| `GET /v1/organizations/{organization_id}` | Returns one, with the caller's role | Member |
| `PATCH /v1/organizations/{organization_id}` | Renames it | Admin |
| `GET /v1/organizations/{organization_id}/members` | Lists the members, including suspended ones | Member |
| `PATCH /v1/organizations/{organization_id}/members/{user_id}` | Changes a role or status | Admin, or owner for owners |
| `POST /v1/organizations/{organization_id}/ownership/transfer` | Makes the member in `user_id` an owner, and the caller an admin | Owner |

Lists take `limit` (at most 100) and `after`, and return `next`: the value of `after` for the next page, or null.
No endpoint adds a member directly: that needs an [invitation](#invitations). Only active members with an enabled
account can become owners.

| Status | Effect |
|---|---|
| Suspended member | Has no access, their own credentials end, and the agent credentials they issued are revoked. Can be made active again, but the credentials cannot |
| Removed member | The same, and is no longer listed. No endpoint undoes this, and an invitation does not either. The row stays, so that their work keeps a name |
| Suspended organization | Neither humans nor agents have access, and it is not listed. No endpoint changes this |

Operators suspend organizations and disable humans [in SQL](../operations/deployment.md#when-something-went-wrong).

**Security events** are saved in the transaction of the change, so neither exists without the other. They hold the
IDs of the actor, the target, the credential concerned and the request, the action, and old and new values. The
actor's `principals.kind` tells whether it was a human or an agent. The database itself adds which human credential
the actor used, and the login of an operator who acted in their name. Requests can only add them, for their own
organization and in their own name. No endpoint reads them, and changes made in SQL are not recorded. A new
privileged operation in IAM calls `record_event` in `navis/iam/audit.py` before its change.

## Invitations

| Endpoint | Does | Requires |
|---|---|---|
| `POST /v1/organizations/{organization_id}/invitations` | Invites an `email` or a `user_id` as `member` or `admin`. Returns the token, once | Admin |
| `GET /v1/organizations/{organization_id}/invitations` | Lists those that can still be accepted, without tokens | Admin |
| `DELETE /v1/organizations/{organization_id}/invitations/{invitation_id}` | Revokes one | Admin |
| `POST /v1/invitations/accept` | Joins the organization, with the `token` in the body | A session of the recipient |

Having the token is not enough: the caller must also be the recipient.

- **By email**, the provider must have confirmed that address at the caller's login. Addresses are ASCII and
  compared in lowercase. Someone who logged in before this feature was deployed must log in again.
- **By user ID**, as shown to that person by `/v1/me`. Use this if the provider does not send `email_verified`, as
  some do not. The invitation does not reveal whether the ID exists.

A token works once, until `NAVIS_INVITATION_LIFETIME_SECONDS` have passed. It stops working if its author is no
longer an active admin or owner, so that a removed admin cannot return with another account. Accepting or revoking
deletes the invitation, and with it the address. The security events remain, and contain neither the address nor
the token. Expired invitations are deleted when the organization creates another. Each recipient has at most one
per organization: to replace it, revoke it first.

An invitation never changes a membership that exists. **A removed member cannot come back with one.**

**The server sends no email.** The frontend builds a link from the token, and must keep it out of logs, `Referer`
headers and analytics:

1. Put the token after `#`, for example `https://app.example.com/join#<token>`. Browsers do not send that part to
   any server.
2. On that page, read the token, remove it from the address bar with `history.replaceState`, and load no
   third-party scripts.
3. If the person must log in first, keep the token in `sessionStorage` meanwhile, not in a URL.
4. Send it in the body of `POST /v1/invitations/accept` after the person confirms.

## Agents

Agents and humans are both principals, but an agent has no login, role or membership.

| Endpoint | Does | Requires |
|---|---|---|
| `POST /v1/organizations/{organization_id}/agents` | Registers one, with a `name` and `permissions` | Admin |
| `GET /v1/organizations/{organization_id}/agents` | Lists them, including suspended ones | Member |
| `GET /v1/organizations/{organization_id}/agents/{agent_id}` | Returns one | Member |
| `PATCH /v1/organizations/{organization_id}/agents/{agent_id}` | Changes its name, status, permissions or sponsor | Admin |
| `POST …/agents/{agent_id}/credentials` | Issues a credential with `permissions` and `expires_in_seconds` (5 minutes to 365 days). Returns the token, once | Admin |
| `GET …/agents/{agent_id}/credentials` | Lists all that were ever issued, without tokens | Admin |
| `DELETE …/agents/{agent_id}/credentials/{credential_id}` | Revokes one, for good | Admin |
| `GET /v1/agents/me` | Tells an agent who it is, and what its credential allows now | A credential |

**The organization owns the agent.** Three humans are recorded, and none of them lends it any permission:

| Human | Meaning |
|---|---|
| `created_by` | Who registered the agent. Never changes |
| `sponsor_id` | Who is responsible for it now. An admin can name another active member |
| `issued_by`, on each credential | Who authorized that credential |

**Permissions.** An agent can have `organization:read` and `members:read`, and nothing that manages. With them it
may call `GET /v1/organizations/{organization_id}` and `GET …/members`. A request may do only what both the agent
and its credential allow at that moment, in the agent's organization.

**Credentials.** A client of any kind sends the token in the header `Authorization: Bearer <token>`, without a
cookie. No `Origin` is needed.

| Refusal | When |
|---|---|
| 401 `invalid_credential` | Malformed, unknown, expired or revoked, or the agent, its organization or the issuer is not active. The response does not say which |
| 400 `ambiguous_authentication` | The request has a session cookie as well, or several credentials |
| 401 `authentication_required` | The endpoint serves only humans, such as `/v1/me` |
| 403 | The agent lacks the permission, or named another organization |

To rotate, issue a second credential, change the clients over, and revoke the first. An agent can have at most two
active credentials. Tokens start with `navis_agent_`, so that secret scanners can find leaked ones, followed by the
credential's ID, which tells which one to revoke.

| Event | Effect on credentials |
|---|---|
| The agent is suspended | All are revoked. After reactivation it needs new ones |
| The issuer is suspended or removed as a member | Those they issued are revoked. The agent stays, and others' credentials continue |
| The issuer is demoted | None. Revoke them if needed |
| An operator disables the issuer in SQL | Those they issued stop working for good, without a security event |
| An operator disables the agent or suspends the organization in SQL | None work until that is undone |

## Human credentials

A human uses the API from a program or the command line with a credential of their own. It works like an agent's,
in the same header, but it is the human who acts, with their role.

| Endpoint | Does | Requires |
|---|---|---|
| `POST /v1/organizations/{organization_id}/credentials` | Issues one to the caller, with `permissions` and `expires_in_seconds` (5 minutes to 90 days). Returns the token, once | A session |
| `GET …/credentials` | Lists the caller's own, without tokens | Member |
| `POST …/credentials/renew` | Replaces the credential that sends the request, which stops working at once | A credential |
| `DELETE …/credentials/{credential_id}` | Revokes one of the caller's own, for good | Member |

- **It opens one organization,** and allows at most the permissions that were chosen when it was issued. The
  caller's current role limits it further. A promotion therefore adds nothing to it.
- **It cannot multiply.** Only a session can issue one, and a renewal ends the old one and never allows more. If a
  thief renews it, the owner's copy stops working, which reveals the theft. If the answer to a renewal is lost, log
  in again or let an operator [recover the owner](../operations/configuration.md#the-first-owner).
- **A renewal keeps only what the caller's role allows at that moment.** After a demotion the new credential has
  lost the rest for good, and may allow nothing. Without the renewal, the old one would have them again after a
  promotion. This describes the code; see [open questions](#open-questions).
- **It ends for good** when its human or their membership is suspended, even if that is undone. The database
  compares counters that it raises at every such change, so nothing can forget it.
- **It cannot** create an organization or accept an invitation. Those need a session.
- Agent credentials that were issued with it stay valid when it is revoked. The security events show which.

Each human can have 10 active ones per organization. Tokens start with `navis_human_`.

### The command line

It is a separate package that [people install](clients.md) on their computers.

| Command | Does |
|---|---|
| `navis login --server <URL>` | Asks for a credential, or reads it from standard input, checks it and stores it. There is no default server |
| `navis whoami` | Shows who you are and what the credential allows |
| `navis orgs` | Lists the organizations it opens |
| `navis credentials` | Lists your credentials |
| `navis renew [--days 30]` | Replaces the stored one |
| `navis revoke [ID]` | Revokes the stored one, or another of yours |
| `navis logout` | Removes the stored one from this computer. It stays valid on the server |
| `navis mcp` | Serves AI tools, which start it themselves. See [MCP](clients.md#mcp) |

The credential is kept in the system's keyring. Without one, for example on a server, it is in
`~/.config/navis/credential`, which only you can read. It is never an argument, because other users could see it
and shells remember it. The command sends it only over HTTPS, or to a server on the same computer.

## From a request to a query

1. An endpoint with a `CurrentHuman` parameter gets the principal from the session cookie, or is not called.
   **Never take a principal ID from the client.**
2. `list_memberships` runs before an organization is chosen. The database then shows only the principal's own
   identity, memberships and organizations.
3. An endpoint with `organization_id` in its path is called only with access to that organization. The refusal does
   not say whether the organization exists. Its parameter decides whom it serves:
   - `CurrentHumanAccess`: humans. It is an `AccessContext`, with a role;
   - `CurrentAccess`: humans and agents. It is an `Access`, on which `require` works alike for both.

   `principal_id` is always the one who really sent the request. Acting on behalf of someone does not exist.
4. Every operation on tenant data takes that context, checks a permission and opens `tenant_transaction`, which:
   - refuses a database login that could bypass row-level security ([ADR 0006](../adr/0006-database-roles.md));
   - sets the principal and the organization until the transaction ends;
   - refuses if the human's role or the agent's permissions are no longer those in the context. Suspension,
     demotion and revocation therefore take effect at the next transaction.

```python
async def archive(session: AsyncSession, access: AccessContext, project_id: UUID) -> None:
    access.require(Permission.MANAGE_PROJECTS)
    async with tenant_transaction(session, access):  # commits, or rolls back on any exception
        ...  # filter by access.organization_id as well: the policy is the second barrier
```

A new tenant table needs forced row-level security with a policy on `iam_current_organization_id()`, and grants for
`navis_runtime`. A test fails if a table has no forced row-level security. The policy should also ask who is there:
`iam_current_role()` is null for agents, and `iam_current_agent_permissions()` for humans.

Lists are paged by ID, and every query starts from an index. Processes keep no state between requests: concurrent
changes are serialized in PostgreSQL, so any number of processes may run. What one computer reached, and what is
not known yet, is in [performance](../operations/performance.md).

## Error codes

Clients branch on `code` ([error contract](system-overview.md#platformerrors-error-contract)). These are the codes of
this module. A unit test compares the table with the code.

| Status | `code` | When |
|---|---|---|
| 400 | `invalid_login` | The login failed, expired or was already used |
| 400 | `invalid_invitation` | The invitation's token is unknown, used, revoked or expired, or its organization or author no longer admits anyone |
| 400 | `ambiguous_authentication` | A credential came with a session cookie or another credential |
| 401 | `authentication_required` | There is no valid session or credential, or the endpoint does not serve this kind of caller |
| 401 | `invalid_credential` | The credential is malformed, unknown, expired, revoked or no longer active |
| 403 | `organization_access_denied` | The caller has no access to this organization, or it does not exist |
| 403 | `permission_denied` | The role or credential does not allow this |
| 403 | `account_disabled` | An operator disabled the account that logs in |
| 403 | `untrusted_origin` | A request with a session comes from an origin that is not configured |
| 403 | `organization_creation_denied` | The server does not let this caller create organizations |
| 403 | `verified_email_required` | The invitation names an email address, and the login provider confirmed none |
| 403 | `wrong_recipient` | The invitation is for someone else |
| 404 | `member_not_found` | The organization has no such member |
| 404 | `invitation_not_found` | The organization has no such open invitation |
| 404 | `agent_not_found` | The organization has no such agent |
| 404 | `credential_not_found` | There is no such active credential |
| 409 | `last_owner` | The organization would have no active owner left |
| 409 | `already_invited` | An invitation for this person is still open |
| 409 | `already_member` | The person is already a member |
| 409 | `membership_removed` | The person was removed, which is final |
| 409 | `member_not_eligible` | The new owner is not another active member with an enabled account |
| 409 | `agent_suspended` | A suspended agent gets no credential |
| 409 | `sponsor_not_eligible` | The new sponsor is no active member |
| 409 | `credential_limit_reached` | Too many credentials are active |
| 409 | `scope_exceeded` | The new credential would allow more than its holder may do |
| 503 | `login_not_configured` | The server has no login provider |
| 503 | `identity_provider_unavailable` | The login provider does not answer |

A request that names a permission twice is a `validation_error`, as the OpenAPI document says (`uniqueItems`).

## Open questions

A person must decide these. Until then, nothing here is a promise to clients.

- **Should a renewal after a demotion narrow the credential for good?** It does today. The alternatives are to refuse
  the renewal, or to keep the chosen permissions and let the current role limit them, as for a credential that is not
  renewed.
- **Are these error codes a contract?** They were written down from the code. The OpenAPI document does not list them, so
  generated clients cannot know them, and a change would not be noticed there.

## What comes later, and where it fits

Nothing in this table exists. `tests/integration/test_later_modules.py` builds units, their members and permissions
for one resource on the interface that other modules have, to prove that the model does not stand in their way.

| Later need | Where it fits | What changes here |
|---|---|---|
| Teams, departments, campuses | A table of units with a parent, and one of their members. Both refer to `organizations` and `memberships` by composite key, so nothing can connect two organizations | Nothing |
| Managers and reporting lines | An attribute of a unit's member, or a table of its own between two memberships | Nothing |
| Work across departments | A human is a member of any number of units | Nothing |
| Permission for one resource | The module that owns the resource: a table that refers to `principals`, so that it works for humans and agents, and a stricter policy | Nothing |
| Roles or policies of one organization | One place turns a role into permissions: `iam/access.py`. It would read them from a table | The check constraint on `memberships.role`, and that function |
| An agent that acts for a human | `Access` gets a second principal beside the one who sent the request, who stays the actor | One field, and one column in `security_events` |
| Approvals | A module with tables of its own. A request and its approval name principals, so an agent can ask and a human decide | Nothing |
| More permissions for agents | A new `Permission` | Two check constraints |
| Work that nobody requested, such as imports | A principal of its own for each organization, as agents have | Perhaps a third `kind` |
| Several login providers at once | `external_identities` already names the issuer | Its rule of one login for each human |
| A member who left and returns | `memberships.status` can go back, and the counters keep old credentials dead | An invitation would have to allow it |

Units, roles and policies must never be derived from agents: an organization works without any.

## Trust boundary

PostgreSQL believes the settings that say who is asking: `navis.principal_id`, `navis.organization_id`, and during
login, authentication, acceptance of an invitation and requests with a credential `navis.credential` or
`navis.human_credential`, `navis.issuer` and `navis.subject`. Only `navis/iam/transactions.py` may set them.

The three login tables belong to no organization. A request reaches a row only by its key: the digest of the secret
that the browser presented, or the issuer and subject that the provider confirmed. Expired attempts and sessions
are the exception, so that each login can delete some. The application can create only active humans, only during a
login, and can attach no second login to anyone.

It can insert two kinds of membership, both only for itself:

- the first owner, in the transaction that creates the organization. An organization that already exists cannot be
  claimed, even if it has no owner;
- the one that an unexpired invitation offers: that organization, that role, and that user if it names one. The
  token's digest opens this invitation and no other row. IAM, not the database, compares the email address.

A transaction of an agent carries the digest of its credential. The digest opens that credential's row and no
other, and the database derives from it the agent's organization and permissions. Only transactions of admins and
owners see other credentials or change agents, and a revocation cannot be undone.

A transaction with a human credential works the same way: `iam_current_role()` is empty unless the credential is
valid for that human and that organization. The permissions chosen for it are checked by IAM, not by the database.

The operator's login can create one human, organization and owner, while `deployment` is empty. After that,
policies restrict it to the credentials of that owner in that organization.

| Mistake or attack | Result |
|---|---|
| A query forgets its organization filter | Row-level security limits it to one organization |
| A transaction sets no context | No rows |
| The context names an organization that the principal cannot enter | IAM refuses. By itself, the database hides the organization and its people's names, but still shows its `memberships` and their `principals`: IDs, roles and statuses. The check for an active role reads these two tables, so their own policies cannot use it |
| Someone runs SQL of their own as the application's login, for example through SQL injection | **Not protected.** They can set any principal and organization |
