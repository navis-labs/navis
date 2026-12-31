# Health and readiness

| Endpoint | Question it answers | Success | Failure |
|---|---|---|---|
| `GET /health/live` | Is the process running? | `200 {"status":"alive"}` | No response |
| `GET /health/ready` | Can it serve requests? | `200 {"status":"ready"}` | `503` Problem Details |

## Liveness

Checks nothing except that the process can answer. It deliberately ignores PostgreSQL:
restarting the application cannot repair a database, and would turn a short outage into a
restart loop.

**Use it to decide whether to restart the process.**

## Readiness

Runs one query and answers within `NAVIS_DATABASE_HEALTH_TIMEOUT_SECONDS`. It fails if PostgreSQL
is unreachable, hangs or rejects the credentials, or if the login could bypass tenant isolation
([ADR 0006](../adr/0006-database-roles.md)).

Three limits apply, each to one thing:

| What | Limit |
|---|---|
| How long startup and each probe wait for the check | `NAVIS_DATABASE_HEALTH_TIMEOUT_SECONDS` |
| How long opening a connection may take, per server address | `NAVIS_DATABASE_CONNECT_TIMEOUT_SECONDS` |
| How long a request waits for a connection or a statement | The pool and statement timeouts |

A connection that opens too slowly for one probe continues in the background, and a later probe
uses it. A slow connection therefore delays readiness but does not prevent it. An open connection
that stops answering is dropped after the health timeout.

It answers one question: does the database work, safely? Checks use a connection of their own, one per
process, kept open between checks. Checks that arrive together share one query, so any number of
probes costs one connection.

Results are not cached, so the next probe immediately tests recovery. Restrict these endpoints
at the network/proxy boundary to the orchestrator and trusted operators, with bounded probe
rates and concurrent requests. Coalescing bounds database work, not the number of HTTP callers.
One cancelled caller cannot cancel the shared query. Shutdown rejects new checks, cancels the
existing query, and gives database cleanup a two-second deadline. Repeated shutdown calls
share that cleanup, even if an earlier caller stops waiting.

**A process whose requests use every pooled connection stays ready.** Requests that cannot get a
connection return `503`. Reporting "not ready" as well would move the same load to the other
processes, and could take all of them out of service while the database is healthy. Watch for
these `503` responses to notice saturation.

It recovers by itself when the database returns. No restart is needed.

**Use it to decide whether to send traffic to the process.** Set the probe's own timeout
above the health timeout, for example 4 seconds.

The first check opens a TLS connection, which takes many round trips. Measured with 100 ms of
latency to Neon, it took 1.3 to 1.8 seconds; later checks took 0.2. Run the API in the same region as the
Neon project: every request pays for the distance too.

### Neon compute suspension

Neon can suspend a compute after a few idle minutes. The next connection starts it, which takes a
few seconds, so readiness may fail a few times before recovering. Two consequences:

- Regular readiness probes are database activity, so they keep the compute running and billed.
- In production, disable suspension for the compute, so that users never wait for a start.

The response says only that the service is not ready. Safe diagnostic metadata is in the logs.

## Investigating a failure

1. Look for `request_failed` with `error_code` `service_unavailable`. `error_type` and the
   `exception` chain provide exception classes, source locations and SQLSTATE codes. Driver
   messages and row values are deliberately omitted.
2. A `TimeoutError` can indicate a hung readiness check or an exhausted request pool. Use the
   route template, source locations and database/pool monitoring to distinguish them.
   Check the server's connections: they carry the service name. Query text can contain customer
   content; inspect it only in authorized database tooling, never copy it into application logs.

   ```sql
   SELECT state, wait_event_type, now() - state_change AS since, query
   FROM pg_stat_activity
   WHERE application_name = 'navis-api'
   ORDER BY state_change;
   ```
3. If the process started during an outage, the logs contain
   `database_unavailable_at_startup`. This is expected, and it becomes ready on its own.
4. `UnsafeDatabaseRoleError` means that `NAVIS_DATABASE_URL` uses a login such as `neondb_owner`. It is
   not an outage, and waiting does not help: use the restricted login.

Successful probes are logged only at `DEBUG`, so that they do not bury real traffic.
