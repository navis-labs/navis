# Performance

What one computer measured in December 2026, and what nobody knows yet. **None of this is a production capacity.**

## How it was measured

```bash
uv run python benchmarks/run.py --humans 1000000 --organizations 10000 --agents 100000 \
  --postgres /opt/homebrew/opt/postgresql@18/bin   # the directory with initdb; about 2 minutes
```

It creates a PostgreSQL 18 cluster that exists only for that run, with the real roles, migrations and row-level
security, fills it with synthetic data, and sends HTTP requests to real `navis-api` processes.

- **Computer:** Apple M2 (4 fast and 4 slow cores), 8 GB memory, macOS 27.2.1, PostgreSQL 18.6 with 512 MB of shared
  buffers and normal durability. Each process has 10 database connections.
- **PostgreSQL, the server and the clients share this computer,** so they compete for its cores, and the network
  between them takes no time.
- *Alone* is one client. *Busy* is 16 clients for each process, and each sends its next request when it has the
  answer. Busy latency therefore mostly shows waiting for a core. It says nothing about more clients than that.
- Each scenario ran for a few seconds. Differences below about 10 % mean nothing.

## One process, 1,000,000 humans, 10,000 organizations, 100,000 agents

No request failed. Times are in milliseconds.

| Request | Alone p50 | Alone p99 | Requests/s | Busy p50 | p95 | p99 | Statements |
|---|--:|--:|--:|--:|--:|--:|--:|
| Liveness, without database | 0.2 | 0.2 | 7,250 | 2.2 | 2.3 | 2.5 | 0 |
| Refused: unknown credential | 2.1 | 2.8 | 633 | 23.1 | 41.3 | 72.0 | 7 |
| Refused: another organization | 3.1 | 17.2 | 554 | 26.2 | 37.8 | 76.6 | 7 |
| Who am I, human credential | 4.4 | 8.3 | 529 | 29.6 | 34.6 | 58.9 | 14 |
| Who am I, agent credential | 4.2 | 9.8 | 511 | 30.0 | 38.4 | 61.9 | 14 |
| Who am I, session | 3.3 | 5.7 | 578 | 27.6 | 30.1 | 32.0 | 14 |
| Read the organization, agent credential | 4.3 | 5.2 | 492 | 32.0 | 33.8 | 78.9 | 14 |
| Read the organization, session | 4.3 | 5.5 | 476 | 33.5 | 36.1 | 37.9 | 14 |
| List my organizations, session | 4.2 | 5.0 | 507 | 30.9 | 34.4 | 60.8 | 14 |
| 50 members of a small organization | 4.9 | 5.8 | 408 | 38.5 | 41.9 | 80.6 | 14 |
| 50 members of an organization of 10,000 | 6.5 | 8.5 | 398 | 39.6 | 43.2 | 71.5 | 14 |
| Change a role, many organizations | 6.5 | 10.7 | 352 | 44.9 | 53.2 | 80.0 | 17 |
| Change a role, always the same organization | 6.3 | 7.9 | 313 | 46.5 | 80.3 | 104.9 | 17 |

*Statements* include `BEGIN`, `COMMIT` and setting the context. Several are sent together, so there are fewer round
trips: see [below](#distance-to-the-database). A request costs 1.5 to 3.0 ms of processor time in the server and 0.6 to
3.9 ms in PostgreSQL. A process used at most 106 MB, and 5 to 9 of its 10 connections were busy.

## More data

Requests per second of one process, and the median alone in milliseconds:

| Request | 10,000 humans | 100,000 humans | 1,000,000 humans |
|---|--:|--:|--:|
| Who am I, human credential | 529 / 3.6 | 517 / 3.7 | 529 / 4.4 |
| Read the organization, session | 464 / 4.3 | 473 / 4.3 | 476 / 4.3 |
| 50 members of the largest organization | 404 / 4.5 | 358 / 5.3 | 398 / 6.5 |
| Size of the largest organization | 100 | 1,000 | 10,000 |
| Size of the database | 26 MB | 184 MB | 1,766 MB |

No request read a whole table at 1,000,000 humans. The cost follows the page and the caller, not the amount of data,
with one exception: a page of members still reads the short membership rows that follow it, about 0.4 ms for each 1,000.

These runs found two defects, both fixed and covered by tests:

- Each connection could keep a plan for the access check that read **every member of the organization, on every
  request**: 7 ms instead of 0.05 ms with 10,000 members. The answers were always right.
- A page of members looked up the names of everyone in the organization: 24 ms instead of 4 ms.

## More processes

Four processes and 64 clients on the same computer, with 1,000,000 humans:

| Request | 1 process | 4 processes | Busy p99, 4 processes |
|---|--:|--:|--:|
| Refused: unknown credential | 633 | 1,757 | 58.1 |
| Who am I, human credential | 529 | 1,018 | 151.1 |
| Who am I, agent credential | 511 | 1,047 | 87.4 |
| Read the organization, session | 476 | 948 | 140.6 |
| Change a role, many organizations | 352 | 577 | 221.4 |
| Change a role, always the same organization | 313 | 336 | 488.1 |

Eight cores ran everything, so this shows only that processes do not block each other. Changes to **one** organization
wait for each other on purpose: more processes do not help, and about 300 changes a second is plenty for one company.

## Distance to the database

Every round trip waits for the network, so their number matters more than anything above. Medians in milliseconds, from
one computer to Neon in Singapore, 85 ms away, before and after requests were changed to send several statements at once:

| Request | Round trips before | After | Before | After |
|---|--:|--:|--:|--:|
| Who am I, agent credential | 13 | 8 | 1,232 | 857 |
| Read the organization, human credential | 13 | 8 | 1,738 | 860 |
| Read the organization, session | 17 | 8 | 1,599 | 794 |
| List my organizations, session | 12 | 8 | 1,081 | 674 |
| Change a role | 21 | 12 | 2,474 | 1,064 |
| Register an agent | 21 | 12 | 2,269 | 1,114 |
| Issue an agent's credential, one request | 22 | 13 | 2,601 | 1,532 |

The first request on a new connection waits about 12 round trips more. `tests/integration/test_connections.py` fails if
a request needs more round trips than this. What remains is deliberate: a request authenticates in one transaction and
does its work in another, which checks the caller's access again, so that a revocation counts at once.

Without any distance the change gains less: requests with a session became 6 to 30 % faster and changes of a role about
17 %, but refusing an unknown credential became about 7 % slower.

## What follows, by calculation only

- **Run the server and the database in the same region.** With 1 ms between them, distance adds 8 to 13 ms to a request.
  With 113 ms, it adds one to one and a half seconds.
- **1,000 authenticated requests a second** need about 1.8 to 2.6 processor cores for `navis-api` by these numbers, so
  plan for four processes on cores like these, and about as much again for PostgreSQL.

## Planning targets that nobody has verified

| Target | State |
|---|---|
| 1,000,000 humans, 10,000 organizations, 100,000 agents | The queries were measured at this size, on one computer for a few seconds |
| 1,000 authenticated requests a second | Reached for *Who am I* only, with four processes and without a network |
| Billions of records | Not measured. No such table exists yet, apart from security events, which nothing deletes or partitions |
| Neon under load, its pooler, and starting from zero | Not measured |
| Hours of load, failover, more connections than the pool has | Not measured |
| Real logins through a provider under load | Not measured |

Before promising anyone a capacity, repeat this in a staging environment with the clients on other computers.
