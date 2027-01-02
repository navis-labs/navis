# Testing

```bash
uv run pytest tests/unit tests/architecture        # no database and no settings
uv run --env-file .env pytest                      # everything
```

| Directory | Covers | Database |
|---|---|---|
| `tests/unit` | Settings, logging, redaction, middleware, errors, the factory, the OpenAPI document, the safeguards of the tests themselves | Not needed |
| `tests/integration` | Transactions, pool behaviour, migrations, readiness during outages, the real server process, Neon's two endpoints, and the command line, SDK and MCP against that process | A disposable Neon branch |
| `tests/architecture` | Import rules, and proof that breaking them is detected | Not needed |

## The Neon test project

Integration tests need a Neon project that is empty and used for nothing else. Set it up once:

1. Create a project named, for example, `navis-test`, with PostgreSQL 18, never inside the project
   that holds production. A region near where the tests run makes them faster: GitHub's runners are
   mostly in the United States, and every new connection takes about 12 round trips. Keep the default role
   `neondb_owner` and database `neondb`, and create no tables.
2. Create an API key limited to that project.
3. Put `NEON_TEST_PROJECT_ID` and `NEON_API_KEY` in `.env`. The API key is for tests only: the
   application never reads it.

If anything is missing, the integration tests stop and say what. They never use
`NAVIS_DATABASE_URL` instead.

## Rules

**Every run has its own Neon branch.** `tests/support/neon.py` creates it, and deletes it at the
end, also after failures. Runs therefore cannot affect each other. If a run is killed, the next
one deletes its branch once it is three hours old.

**Nothing is erased before the server has proved what it is.** The tests connect over TLS with
channel binding, and then require that:

- the project and branch IDs that the server reports are those of the branch just provisioned.
  Hostnames and database names are not proof;
- the branch holds no tables and no other database, so it was not made from real data;
- the database `navis_test` does not exist yet. The tests create it, and erase only that one.

**Skipped tests fail the run.** A skipped test proves nothing but looks like success.

**Database behaviour is tested on Neon.** SQLite, mocks and a local PostgreSQL are not substitutes.
Requests use the pooled endpoint and migrations the direct one, as in production. A test uses the
direct endpoint for requests only to observe single connections in the server.

**Tests use the roles of [ADR 0006](../adr/0006-database-roles.md),** because Neon's default role bypasses
row-level security. Requests use a restricted login and migrations use `navis_migrator`. Each run creates
them, and a login for `navis-admin`, with random passwords and drops them afterwards. Only the `admin` connection and the `unsafe` settings,
which prove that the application refuses it, use the default role.

**Credentials are masked in reports.** `tests/support/redaction.py` replaces the Neon API key and the
database passwords, and parts of them. This is a safety net, not a guarantee. It misses secrets that were
not passed to `hide()`, encoded secrets, and output that pytest does not capture, such as with `-s`. If
the API key may have been exposed, revoke it. The passwords open only the run's own empty branch, or in
CI the empty test project.

**Outages are simulated by a TCP proxy** between the application and Neon, which can drop
connections or stop answering.

**A test that runs for 60 seconds is stopped and fails.** The limit is `timeout` in
`pyproject.toml` and includes the fixtures. Allow for distance: a new connection takes about 12 round trips.
`tests/support/deadline.py` cancels an asynchronous test inside its event loop, as a server cancels a request, so
that its fixtures can close what it used and later tests are not affected. pytest-timeout alone would interrupt
the loop itself. It stays as the backstop after 90 seconds, for a test that does not react.

**Do not raise the limit to make a test pass.** Find out what it waits for. If it only checks too much, split it and
keep every assertion.

**Warnings are errors.** This catches leaked connections and deprecated calls.

## Writing tests

- Build settings with `make_settings(...)` from `tests/support/app.py`. It ignores your shell.
- Use `make_client(app)` for plain HTTP behaviour, or `running(app)` when the test needs real
  startup and shutdown.
- Use the `logs` fixture to check log output. It runs the real pipeline, including redaction.
- In integration tests, use `database` for sessions, `admin` for an independent connection,
  `empty_database` to start clean, `proxy` to break the network and `either` for behaviour that
  must be the same through both endpoints. `migrated` gives the real schema, sent as one script.
- `await meet("priya")` logs in through the provider, about 30 round trips. Use it where logging in or creating an
  organization is what the test is about. Otherwise use `await meet.again("priya", "mei")` and `northwind`, which
  store the same rows directly. A test compares them with what the real requests store.
- Every request of a test pays for the distance. `tests/integration/test_connections.py` fails if a request needs more
  round trips than today.
- Test the failure as well as the success. For a new rule, check that the test fails when the
  rule is broken.

## What CI runs

The active workflow in this repository runs only unprivileged checks on pull requests, selected
pushes and scheduled runs:

| Job | Checks |
|---|---|
| Quality | Ruff lint and format, Pyright, architecture and unit tests |
| Packaging | Wheel, source archive, migrations and isolated client installations |
| Security | Dependency audit and redacted secret scanning |
| Contributor checks | The three checks above succeeded; **not full verification** |

There are no Neon secrets, integration jobs or verification artifact uploads in active contributor
CI. Logs in a public repository must be treated as public. The check does not certify production
readiness or imply that the integration/benchmark suites passed.

### Trusted full verification

The complete nine-suite workflow and its reusable integration workflow are retained as inactive
references in `verification/private-ci/`. They are not GitHub Actions workflows here. In a
separate, maintainer-controlled private runner repository, run the tests on an exact reviewed checkout. For a trusted private staging copy, place the
reference `ci.yml` at `.github/workflows/full-ci.yml` and its companion at
`.github/workflows/integration.yml` (leave contributor CI unchanged). Review the workflow-only
overlay and record both the original candidate commit and private tested commit; compare all
non-workflow files to the candidate before accepting evidence. Do not simply run an older
archived implementation. Use an empty test-only Neon project, with
an API key restricted to that project and a test-only database password. Never attach those
secrets to the public core.

Seven independent integration groups (login, organizations, invitations, agents, clients,
platform, benchmark) each create a disposable branch, run their tests and delete the branch.
The private reference workflow requires complete evidence from every suite. A unit test checks
that every integration test file belongs to exactly one group. Missing or skipped evidence
blocks full verification.

The maintainer must review the exact proposed tree, including workflows and dependencies,
before privileged execution, repeat verification when it changes, and enforce a trusted full
verification gate before accepting contributions. Contributor checks are not a replacement.
Until the private verification path is established, do not merge external contributions.
Require approval of fork workflows, use read-only default tokens, and never run proposed code
with write tokens, deployment credentials or `pull_request_target`.

There is no coverage percentage target. Reviewers should ask whether each important behaviour
has a test that would fail if it broke.

## Verification evidence

In the private full-verification workflow, every suite writes a pytest JUnit report on the runner. `verification/evidence.py` reduces it to numbers, and
*Required checks* combines them in a dashboard: **Private Actions → CI → the run → Summary**. Artifacts and summaries hold only
numbers, the result and where they come from, and for the [benchmark](#organization-benchmark) the names of its synthetic
scenarios with the status and code of each answer. Other test names appear only in the log of a job, and test output,
credentials and organization data are never uploaded. Artifacts are deleted after 14 days.

| Recorded | Meaning |
|---|---|
| Source commit | The last commit of the pull request, or the pushed commit |
| Base commit | For a pull request, the commit of the base branch that was merged for the test |
| Tested checkout | What really ran. For a pull request this is GitHub's temporary merge of the two |
| Run and attempt | The attempt in which the suite ran last |
| Tests, failed tests | Unique test cases |
| Failures, errors | Events. A test that fails and whose fixture then fails too is one failed test with two events |
| Missing, unexpected | Test cases that differ from the baseline |

Anything missing, malformed, duplicated, unexpected, skipped or from another revision is not a pass.

**After adding, removing or renaming a test, update the baseline** and commit it with the test:

```bash
uv run python -m verification.baseline
```

It refuses to drop a test. If you removed or renamed one on purpose, add `--accept-removals` and give the reason in the
pull request. It needs no database. `verification/baseline.json` lists the test functions of every suite with their number of cases,
so a test that disappears is a removed line in the diff. Ask for the reason in the review. A unit test compares the
baseline with the repository, and every suite compares it with what really ran. The suites come from `verification/private-ci/ci.yml`.

**Repeating a part of a run.** The newest evidence of every suite counts, also if it is a failure. Evidence of an earlier
attempt is used only from the same run and revision, and only if GitHub reports its job as successful.

- *Re-run failed jobs* is enough if Quality, Packaging or Security failed.
- If the tests of an integration group failed, its Neon branch is already deleted. Re-run its job *Create Neon branch*
  instead: GitHub then also repeats the jobs that depend on it. *Re-run all jobs* works too.

The evidence covers test results on synthetic data. It says nothing about accuracy in production, and it is not a
production health monitor.

## Organization benchmark

`verification/datasets/organizations/v1` describes four invented organizations, their people and agents, and scenarios
with the answer that the documented rules require. `tests/integration/test_benchmark.py` stores that world in the test
database, sends every request of a scenario to the application, and compares the answers. The private full-verification workflow runs it as the group
*benchmark*, and the private dashboard shows the result.

| File | Content |
|---|---|
| `dataset.json` | Name, version, and the digest of everything below |
| `world.json` | People, organizations, roles and agents |
| `scenarios/<layer>-<capability>.json` | Steps: a request with its expected status, code and content, a login, or something an operator does in SQL |

A refused request must also change nothing in any organization. Three things are checked only where a step asks for them:
`absent` names text that the answer must not contain, such as a token, `isolated_from` names organizations of which
nothing may be revealed or changed, and `body` names the content that must be there. Fields that `body` does not name are
not compared. If the documentation says that something is refused but not with which code, a step expects
`"refused": true`: any 4xx answer.

```bash
# Check the dataset. This needs no database.
uv run python -m verification.benchmark
# Run it on a disposable Neon branch. BENCHMARK_RESULTS keeps the result in a file.
BENCHMARK_RESULTS=/tmp/benchmark.json uv run --env-file .env pytest tests/integration/test_benchmark.py
```

**Reading one scenario in the evidence**

**Illustration only.** These invented outcomes are not a run. A scenario is a sequence of steps.
Each request with an expected outcome contributes one check. For example,
`platform.service.healthy` has two checks. Here is a fragment of the `scenarios` object:

```json
{
  "platform.service.healthy": [
    {"expected": "200", "actual": "200"},
    {"expected": "200", "actual": "503", "problems": ["the status or code differs"]}
  ]
}
```

Read the second row before diagnosing the result. The rule called for 200 and the recorded
response was 503. That is evidence of a failed check. If the array ended after the first row,
the report would say `stopped after 1 checks`. There would be no evidence of a second response.
In both examples only one of two checks matches and the scenario does not pass. Missing checks
stay in the denominator. If the entire report says `There is no usable result.`, first check
the evidence file and dataset version and digest. There is no score to interpret.

A complete match demonstrates conformance to the checked rules for this synthetic world.
It does not estimate how often real customers get the right result. Contributor CI runs unit
and architecture tests, including checks on the benchmark code. It does not run the full
Neon integration suite or the organization benchmark against the application.

**When a check differs**, first decide which side is wrong. Fix the application if it breaks a documented rule. Change an
expectation only if the rule itself was read wrongly or has changed, never to match what the application answers. Every
change needs a new `version` and `digest` in `dataset.json`, so it is visible in the review.

**Adding a layer,** such as Signals. The engine, the evidence and the dashboard stay as they are:

1. Document the rules first. Every scenario names the section that holds its rule.
2. Add `scenarios/signals-<capability>.json` to `organizations`, with a new `version` and `digest`, also in
   `tests/unit/test_verification_benchmark.py`. Its fields `layer` and `capability` name the row in the report. Add
   scenarios only for what exists: a unit test compares every request with the OpenAPI document.
3. **Add the tables of the layer to `state()`** in `tests/integration/test_access_matrix.py`. Otherwise "a refused request
   changes nothing" and "nothing changed in another organization" do not cover them, and nothing warns you.
4. Add its operations to the tables in that file. A test fails until every operation is there.
5. If scenarios need something that exists beforehand, describe it in `world.json` and create it in `World.build` of
   `tests/integration/test_benchmark.py`. Usually steps can create it instead.
6. Put new integration test files in a group of `verification/private-ci/ci.yml`, and update the baseline.

The group *benchmark* has 30 minutes in CI. When it comes near, give the layer a dataset and a group of its own. A layer
whose answers cannot be compared exactly, such as Reasoning, needs its own measure beside this one: do not loosen the
comparison here.

**The challenge** in `verification/datasets/organizations-challenge/v1` has difficult cases that the benchmark lacks: people
with different roles in two organizations, owners who cannot act, credentials that outlive others, and invitations whose
author or organization has stopped. It is held out: CI does not run it, and neither it nor the application is tuned to its
result. Its expectations come from `docs/` and the OpenAPI document, and `inferred` marks those that these do not state
directly. Nobody has reviewed them independently yet. Someone who has not read the code should answer
[the questions](../../verification/datasets/organizations-challenge/v1/REVIEW.md) before seeing the scenarios.

```bash
BENCHMARK_DATASET=verification/datasets/organizations-challenge/v1 BENCHMARK_RESULTS=/tmp/challenge.json \
  uv run --env-file .env pytest tests/integration/test_benchmark.py
```

**The external dataset** in `verification/datasets/amazon-access/v1` has 100 people of 21 companies from the
[Amazon Access Samples](https://doi.org/10.24432/C5JW2K) (UCI, CC BY 4.0), an anonymized directory of 36,063 people. CI does
not run it. Three things stay apart:

| File | Holds |
|---|---|
| `people.csv`, `source.json` | For each sampled person their company, a group and a rank by access. Citation, license and changes, hashes and sizes of the raw files, and what was counted, repeated or malformed |
| `world.json` | The same in the terms of NavisLabs: people are humans, and companies are organizations |
| `scenarios` | Invented operations, with the answers that our documentation requires |

- **Access in the source is no expectation.** It says who had access to hosts and groups, for which NavisLabs has nothing.
  It only chooses who takes part: people without any access start without a membership and are invited, those whose
  access was removed are removed, and those who got it back are suspended and return.
- **Roles are invented.** The source has none. Whoever has most access owns the organization, and the next one is admin
  if it has five members.
- **Left out:** hosts, groups, departments, rollups and managers. The IDs of managers match no person.
- **Renumbered:** no ID of a person, company or department is copied, because the benchmark does not need them. This is
  no protection against someone who has the source: it is public, and the sample can be repeated from it.

The license asks for the citation, a link to the license and a note of the changes. All are in `source.json`; keep them
there. The raw files (4.8 GB) are not in the repository, and `.gitignore` names them and their archive. This makes the
dataset from them in about 20 seconds with less than 100 MB of memory, always the same:

```bash
uv run python -m verification.amazon_access ~/Downloads/amzn-anon-access-samples
```

**Running one of them.** Several runs can share the scenarios with `-k`, each on a branch of its own, which is faster. The
report puts them together, and is the one that the dashboard shows. Keep the results of each dataset apart.

```bash
export BENCHMARK_DATASET=verification/datasets/amazon-access/v1
BENCHMARK_RESULTS=verification/results/a.json uv run --env-file .env pytest tests/integration/test_benchmark.py -k "identity or input or membership"
BENCHMARK_RESULTS=verification/results/b.json uv run --env-file .env pytest tests/integration/test_benchmark.py -k "not (identity or input or membership)"
uv run python -m verification.benchmark $BENCHMARK_DATASET verification/results/[ab].json
```

The times in a report are those of a caller, with the way to the database: from India to Singapore it is most of them.

Run each dataset separately and retain evidence privately for the exact tested revision. No historical private run reports are included in this snapshot.

**What it does not show.** Except for the external dataset, the data is invented, so the numbers are conformance to
documented rules and no accuracy in production. Login uses the test identity provider, the application runs inside the test
process, and an expiry is set in
SQL because time cannot be made to pass. Load, concurrency and customer data are not covered.
