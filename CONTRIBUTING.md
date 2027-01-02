# Contributing

## Start contributing

1. Browse [good first issues](https://github.com/navis-labs/navis/labels/good%20first%20issue)
   or propose a scoped change in an issue. Check that nobody is already working on it.
2. Fork this repository, clone your fork, and create a feature branch from the current public
   `main`. Keep changes focused on the issue.
3. Run the checks below. Open a pull request against `main` with the issue link, actual tests
   run, and any remaining limitations.
4. Respond to maintainer feedback. A maintainer reviews the change and runs trusted verification
   separately before accepting it. Contributors do not need access to maintainer infrastructure.

### Fast path: no database needed

From the cloned repository root (install [uv](https://docs.astral.sh/uv/) first):

```bash
uv python install 3.14
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest tests/unit tests/architecture
```

These checks do not require database credentials or a live Neon project. For changes that affect
database behavior, use the isolated development setup below, or explain which integration
checks you could not run. Never weaken tests to obtain a passing result.

See the [Fedora database-free setup verification](docs/development/contributor-setup-verification.md)
for a recorded contributor run.

## Setup for the running backend

Follow the [quick start](README.md#quick-start). Development uses Neon, like every other environment.
Use a separate, empty development project and create a branch for yourself in the Neon console.
Create the restricted roles from the deployment guide and copy their two connection strings into
`.env`, in quotes:

| Variable | Connection string |
|---|---|
| `NAVIS_DATABASE_URL` | With connection pooling: the hostname contains `-pooler` |
| `NAVIS_DIRECT_DATABASE_URL` | Without connection pooling |

Keep `sslmode=require&channel_binding=require`. The application refuses to start if the two are
swapped, point at different databases, or do not authenticate the server. Never branch from a production project, even schema-only: roles and their credentials may be inherited.

`navis-api` and `alembic` read `.env` from the directory you run them in, unless
`NAVIS_ENVIRONMENT` is already set. Variables set in your shell win over the file.

| Symptom | Cause |
|---|---|
| `Invalid configuration:` followed by a list | The listed variables are missing or wrong. Did you create `.env`, and run the command from the repository root? |
| `/health/ready` returns 503 a few times, then 200 | Neon was starting a suspended compute, or is far away |
| `/health/ready` keeps returning 503 | Look for `exception` in the `request_failed` log line. `UnsafeDatabaseRoleError` means that the [database roles](docs/operations/deployment.md#1-create-the-database-and-its-roles) are missing. |

## Changes

Follow the [dependency boundaries](docs/architecture/dependency-boundaries.md). Keep changes focused;
add a product module only with real functionality and its boundary checks. Keep migrations
compatible with the deployed application.

Add a dependency with `uv add <package>` (`--dev` for tools), and commit `pyproject.toml` and
`uv.lock` together. Explain in the pull request why a new runtime dependency is needed.

For backend and integration changes, before requesting review:

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest tests/unit tests/architecture
uv run --env-file .env pytest tests/integration
```

Integration tests include migration consistency and run on a disposable Neon branch, which needs
access to a test project. See [testing](docs/development/testing.md). All contributor workflows
are unprivileged. Full verification requires a maintainer-reviewed exact revision in separate,
private test infrastructure. Do not merge contributions on contributor checks alone or attach
Neon secrets to this public-core repository. Include actual check
results and limitations in the pull request. Never commit credentials, `.env` files or customer
data. Use the [security policy](SECURITY.md) for vulnerabilities, not a public issue.

## Contributions and reviews

Read the [roadmap](ROADMAP.md) before proposing a new connector, data model or product layer.
The roadmap describes planned capabilities, not an instruction to implement unfinished
architecture without review.

Keep changes small and include reproduction steps, actual test outcomes, and limitations.
By submitting a contribution, you confirm you have the right to submit it under the
repository's MIT license; preserve third-party notices. Do not submit code from a proprietary
project unless you have the necessary permission. Follow the
[code of conduct](CODE_OF_CONDUCT.md).

Maintainers review changes to workflows, IAM, migrations, packaging, datasets and architecture
before trusted CI. No production credentials or customer data may be used for review.
