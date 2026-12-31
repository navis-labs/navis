# NavisLabs — organizational intelligence infrastructure

NavisLabs is open-source infrastructure for making organizational information usable by
people, software and AI agents. The goal is to give them a shared, permission-aware view of
what is happening, what is current and what they are allowed to do.

The backend is a modular monolith: one codebase and one PostgreSQL database, divided into
modules whose boundaries are checked in CI. NavisLabs Cloud uses [Neon](https://neon.com) PostgreSQL, and
[self-hosting](docs/operations/deployment.md) works with any PostgreSQL 18.

**Current state: developer preview (pre-release) — platform foundation and identity and access management.** The application starts, connects to
PostgreSQL, reports its health and handles errors. Humans log in through any
[OpenID Connect provider](docs/architecture/identity-and-access.md#login), and create and manage
[organizations](docs/architecture/identity-and-access.md#organizations-and-members), which others join
[by invitation](docs/architecture/identity-and-access.md#invitations). Organizations can also register
[agents](docs/architecture/identity-and-access.md#agents), which authenticate with credentials of their own. A
self-hosted server also works [without any login provider](docs/operations/configuration.md#the-first-owner), through
the [command line](docs/architecture/identity-and-access.md#the-command-line). The same credentials work in the
[Python SDK and the local MCP server](docs/architecture/clients.md). Signals, Memory, State, Context and Reasoning are not implemented yet. Do not use this
pre-release with customer data or as a production service.

## What you can build today

- Give humans and AI agents separate identities in the same organization.
- Build tenant-aware applications using organization membership, roles and credentials.
- Connect an application through the HTTP API or Python SDK, or an AI tool through the local MCP server.

The next planned layer is **Signals**, the ingestion and provenance foundation for organizational
information. [See the roadmap](ROADMAP.md) for the proposed scope, later layers and work that
is not yet available.

## Quick start

Use an isolated, empty [Neon](https://neon.com) development database and
[uv](https://docs.astral.sh/uv/) 0.13.15 or later. uv installs Python 3.14 itself.
Do not point this setup at a production project or use real customer data.

1. Install the locked dependencies and create the local configuration:

   ```bash
   uv sync --locked
   test -e .env || cp .env.example .env
   ```

2. [Create the database and its roles](docs/operations/deployment.md#1-create-the-database-and-its-roles)
   on the empty development branch. In `.env`, use the restricted runtime login for
   `NAVIS_DATABASE_URL` (pooled) and the separate migrator login for
   `NAVIS_DIRECT_DATABASE_URL` (direct). Do not use `neondb_owner` as the application login.
   The [configuration guide](docs/operations/configuration.md) explains the required SSL options.

3. Migrate, then start:

   ```bash
   uv run --no-sync alembic upgrade head
   uv run --no-sync navis-api
   ```

4. In another terminal, check readiness:

   ```bash
   curl --fail http://127.0.0.1:8000/health/ready
   ```

   API documentation is at `http://127.0.0.1:8000/docs`. To exercise human and agent
   identity, follow [the first-owner setup](docs/operations/deployment.md#4-create-the-first-owner)
   with invented data. The checks to run before a pull request are in
   [contributing](CONTRIBUTING.md#changes).

The source-only developer preview targets people building software or AI agents that need organization and identity infrastructure. It is not a complete organizational intelligence system yet. The current development packages are intentionally not published to a package index.
Install from the reviewed repository checkout, not from an unrelated package called `navis`.

## Contribute

New contributors can start without a database using the unit and architecture checks.

- [Good first issues](https://github.com/navis-labs/navis/labels/good%20first%20issue)
- [Help wanted](https://github.com/navis-labs/navis/labels/help%20wanted)
- [Contribution guide](CONTRIBUTING.md) and [development roadmap](ROADMAP.md)
- [Security reporting](SECURITY.md) — do not report vulnerabilities in public issues.

We welcome reproducible bug reports, documentation, tests, client examples and thoughtful
design feedback. Discuss larger architectural changes before starting implementation.

## Documentation

**Architecture**
- [System overview](docs/architecture/system-overview.md): what exists, how a request flows, and each component
- [Dependency boundaries](docs/architecture/dependency-boundaries.md): who may import whom, and how to add a module
- [Identity and access](docs/architecture/identity-and-access.md): login, organizations, roles and the limits of tenant isolation
- [Clients](docs/architecture/clients.md): the identity contract, the Python SDK and MCP
- [Database strategy](docs/architecture/database-strategy.md): Neon endpoints, sessions, transactions and migrations
- [Security principles](docs/architecture/security-principles.md): what is protected, and what is not yet

**Development and operations**
- [Contributing](CONTRIBUTING.md): setup, troubleshooting and checks
- [Reporting a vulnerability](SECURITY.md)
- [Testing](docs/development/testing.md)
- [Verification scope and release gates](docs/development/open-source-release.md): what is evaluated and what remains unverified
- [Deployment](docs/operations/deployment.md): install, upgrade, back up and repair a server
- [Configuration](docs/operations/configuration.md): every environment variable
- [Health and readiness](docs/operations/health-and-readiness.md)
- [Performance](docs/operations/performance.md): what was measured, and what was not

**Decisions**
- [0001: Greenfield modular monolith](docs/adr/0001-greenfield-modular-monolith.md)
- [0002: Technology stack](docs/adr/0002-technology-stack.md)
- [0003: Database and transactions](docs/adr/0003-database-and-transactions.md)
- [0004: Future tenant isolation](docs/adr/0004-future-tenant-isolation.md)
- [0005: Neon PostgreSQL in every environment](docs/adr/0005-neon-postgresql.md)
- [0006: Separate database roles for requests and migrations](docs/adr/0006-database-roles.md)

## License and contributions

The application code is licensed under [MIT](LICENSE). The derived Amazon Access Samples
benchmark is separately attributed under CC BY 4.0; see its
[dataset notice](verification/datasets/amazon-access/NOTICE.md).
See [Contributors](AUTHORS.md), [Contributing](CONTRIBUTING.md), [Code of conduct](CODE_OF_CONDUCT.md) and
[Security reporting](SECURITY.md).
