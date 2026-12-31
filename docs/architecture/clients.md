# Clients

Everything outside the server uses the same HTTP API: browsers, the command line, SDKs and MCP. A client
decides nothing about permissions. It sends a credential, and the server says what that allows.

| Package | Contains | Needs |
|---|---|---|
| `packages/sdk` (`navis_sdk`) | The Python client | `httpx2` |
| `packages/cli` (`navis_cli`) | The command `navis`, with `navis mcp` | The SDK, `keyring`, `mcp` |

Neither contains or needs the server, and both run on Python 3.13 or later. They know no hosted service:
whoever runs them names the server. They are not published yet. From a checkout, use `uv run navis`, or install
the command with `uv tool install ./packages/cli`.

## One identity contract

`GET /v1/identity` answers every kind of caller in the same form:

```json
{
  "id": "019b6a4e-…",
  "type": "agent",
  "display_name": "Release bot",
  "access": {
    "organization_id": "019b6a4d-…",
    "role": null,
    "permissions": ["organization:read"],
    "credential_id": "019b6a4f-…",
    "expires_at": "2027-01-28T09:00:00Z"
  }
}
```

| Caller | `type` | `access` |
|---|---|---|
| Browser session | `human` | Null: a session can enter all organizations of its human, listed by `GET /v1/organizations` |
| Human's credential | `human` | Its one organization, the human's role, and what both the role and the credential allow |
| Agent's credential | `agent` | Its one organization, no role, and what both the agent and the credential allow |

- It describes the moment of the request. The server checks again at every request, so clients must not keep it
  as a permission.
- An agent is never described by its sponsor or whoever issued its credential. Acting for a human does not exist.
- The server ignores IDs and roles that a client claims. A path that names another organization is refused.
- Every response has an `X-Request-ID`, which finds the request in the log.

In the server, the same facts are an `Access`: `kind`, `principal_id`, `organization_id`, `permissions` and
`credential`. `authenticate_token` in `navis.iam.api` is the only place that turns a token into one.

**For an SDK in another language,** the contract is the OpenAPI document, the header `Authorization: Bearer`, and the
[errors](system-overview.md#platformerrors-error-contract). It must also keep the rules that the Python SDK keeps:

1. Send the credential only over HTTPS, or to the same computer, and only to the server that the user named.
2. Never follow a redirect.
3. Decide by `status` and `code`, and accept fields and values that are new.
4. Keep the credential out of errors, logs and the text form of objects.

## Python SDK

```python
from navis_sdk import AuthenticationError, Navis, PermissionDeniedError

with Navis("https://navis.example.com", credential, timeout=10) as navis:
    me = navis.identity()
    company = navis.organization()
    members = navis.request("GET", f"/v1/organizations/{company.id}/members")
```

| Error | Meaning |
|---|---|
| `ConfigurationError` | Unsafe address, or not a credential. Nothing was sent |
| `ServerUnreachableError`, `ServerTimeoutError` | No answer. Nothing is retried |
| `UnexpectedResponseError` | A redirect, or an answer that is not the server's |
| `AuthenticationError` (401), `PermissionDeniedError` (403), `ApiError` | The server refused, with `code` and `request_id` |

It covers identity and the organization. Other endpoints get methods when they are needed, and `request` reaches
them until then. `timeout` limits each silence of the server, not the whole request.

## MCP

`navis mcp` is a local MCP server for AI tools, over standard input and output.

| Tool | Returns |
|---|---|
| `whoami` | The human or agent, its organization, role, permissions and the expiry of the credential |
| `get_organization` | The organization's ID, kind, name and the caller's role |

Both only read and take no arguments, so a model cannot be talked into asking for something else. Neither shows
the credential or its ID.

The credential comes from `NAVISLABS_SERVER` and `NAVISLABS_CREDENTIAL`, or from `navis login` if neither is set. It is
read for every call, so logout, renewal and revocation take effect at once in a running session. The configuration
that AI tools need is in [the package](../../packages/cli/README.md).

**Give an agent its own credential.** With the credential of `navis login`, the AI tool acts as you, and the
security events say so.

### Remote MCP is not offered yet

A remote MCP server needs OAuth, not our credentials in a header. The
[specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) (2026-07-28) requires that it:

- acts as an OAuth 2.1 resource server and publishes Protected Resource Metadata (RFC 9728), which names its
  authorization servers;
- accepts only tokens that were issued for itself (RFC 8707), and passes none of them on.

It leaves local servers out, which should read their credentials from the environment, as `navis mcp` does.

What that needs here: a choice of authorization server that self-hosted installations can have too, and one new way to
authenticate in `navis.iam`, which turns a verified token into the same `Access`. Tools, clients and permissions
stay as they are.
