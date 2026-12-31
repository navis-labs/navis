"""Measure the real server against a PostgreSQL cluster that exists only for this run.

    uv run python benchmarks/run.py --humans 100000 --organizations 10000 --agents 10000

Everything runs on this computer: PostgreSQL 18, `navis-api` and the clients, which compete for
its processors. The numbers compare revisions and data sizes. They are not a production capacity.
See docs/operations/performance.md.
"""

import argparse
import asyncio
import json
import os
import random
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any, LiteralString
from uuid import UUID

import httpx
import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
DATABASE = "navis_test_benchmark"
ROLES: LiteralString = """
CREATE ROLE navis_runtime NOLOGIN;
CREATE ROLE navis_operator NOLOGIN;
CREATE ROLE navis_api_1 LOGIN PASSWORD {password};
GRANT navis_runtime TO navis_api_1 WITH INHERIT TRUE, SET FALSE, ADMIN FALSE;
CREATE ROLE navis_migrator LOGIN PASSWORD {password};
REVOKE ALL ON DATABASE {database} FROM PUBLIC;
GRANT CONNECT ON DATABASE {database} TO navis_runtime, navis_migrator;
ALTER SCHEMA public OWNER TO navis_migrator;
CREATE EXTENSION pg_stat_statements;
"""
# Organization 1 has 1 % of all humans, at most 10,000. The others share the rest. The first member
# of each is its owner. Every fifth human is also a member somewhere else. Secrets are derived from
# row numbers, so that the clients know them.
SEED: tuple[LiteralString, ...] = (
    "SET session_replication_role = replica",  # no foreign key checks: the data is consistent
    "SET synchronous_commit = off",
    "CREATE SCHEMA seed",
    "CREATE UNLOGGED TABLE seed.humans AS "
    "SELECT n, uuidv7() AS id, CASE WHEN n <= least(%(humans)s / 100, 10000) THEN 1 "
    "ELSE 2 + n %% (%(organizations)s - 1) END AS home FROM generate_series(1, %(humans)s) n",
    "CREATE UNLOGGED TABLE seed.organizations AS "
    "SELECT n, uuidv7() AS id FROM generate_series(1, %(organizations)s) n",
    "CREATE UNLOGGED TABLE seed.agents AS SELECT n, uuidv7() AS id, uuidv7() AS credential, "
    "1 + n %% %(organizations)s AS home FROM generate_series(1, %(agents)s) n",
    "CREATE UNLOGGED TABLE seed.credentials AS "
    "SELECT n, uuidv7() AS id FROM generate_series(1, %(humans)s) n",
    "ANALYZE seed.humans, seed.organizations, seed.agents, seed.credentials",
    "INSERT INTO principals (id, kind, status) SELECT id, 'human', 'active' FROM seed.humans",
    "INSERT INTO principals (id, kind, status) SELECT id, 'agent', 'active' FROM seed.agents",
    "INSERT INTO human_identities SELECT id, 'human', 'Human ' || n FROM seed.humans",
    "INSERT INTO external_identities (issuer, subject, principal_id) "
    "SELECT 'https://login.example', 'subject-' || n, id FROM seed.humans",
    "INSERT INTO organizations (id, kind, name) "
    "SELECT id, 'shared', 'Organization ' || n FROM seed.organizations",
    "INSERT INTO memberships (organization_id, principal_id, role, status) "
    "SELECT o.id, h.id, CASE row_number() OVER (PARTITION BY h.home ORDER BY h.n) "
    "WHEN 1 THEN 'owner' WHEN 2 THEN 'admin' ELSE 'member' END, 'active' "
    "FROM seed.humans h JOIN seed.organizations o ON o.n = h.home",
    "INSERT INTO memberships (organization_id, principal_id, role, status) "
    "SELECT o.id, h.id, 'member', 'active' FROM seed.humans h "
    "JOIN seed.organizations o ON o.n = 2 + (h.n * 7919::bigint) %% (%(organizations)s - 1) "
    "WHERE h.n %% 5 = 0 ON CONFLICT DO NOTHING",
    "CREATE UNLOGGED TABLE seed.owners AS SELECT o.n, o.id AS organization, m.principal_id AS id "
    "FROM seed.organizations o JOIN memberships m ON m.organization_id = o.id AND role = 'owner'",
    "INSERT INTO browser_sessions "
    "(digest, principal_id, principal_epoch, expires_at, absolute_expires_at) "
    "SELECT sha256(convert_to(lpad(n::text, 43, 's'), 'UTF8')), id, 0, "
    "now() + interval '8 hours', now() + interval '7 days' FROM seed.humans",
    "INSERT INTO human_credentials (id, principal_id, organization_id, digest, permissions, "
    "principal_epoch, membership_epoch, expires_at) "
    "SELECT c.id, h.id, o.id, sha256(convert_to('navis_human_' || replace(c.id::text, '-', '') "
    "|| '_' || lpad(h.n::text, 43, 'x'), 'UTF8')), "
    "'{organization:read,members:read,members:manage}', 0, 0, now() + interval '30 days' "
    "FROM seed.humans h JOIN seed.credentials c USING (n) JOIN seed.organizations o ON o.n = home",
    "INSERT INTO agents "
    "(principal_id, kind, organization_id, name, permissions, sponsor_id, created_by) "
    "SELECT a.id, 'agent', o.organization, 'Agent ' || a.n, '{organization:read,members:read}', "
    "o.id, o.id FROM seed.agents a JOIN seed.owners o ON o.n = a.home",
    "INSERT INTO agent_credentials (id, organization_id, agent_id, digest, permissions, "
    "issued_by, issuer_epoch, expires_at) "
    "SELECT a.credential, o.organization, a.id, sha256(convert_to('navis_agent_' || "
    "replace(a.credential::text, '-', '') || '_' || lpad(a.n::text, 43, 'x'), 'UTF8')), "
    "'{organization:read,members:read}', o.id, 0, now() + interval '30 days' "
    "FROM seed.agents a JOIN seed.owners o ON o.n = a.home",
    "INSERT INTO security_events (organization_id, actor_id, action, target_id, changes) "
    "SELECT o.organization, o.id, 'membership.updated', h.id, '{}' "
    "FROM seed.humans h JOIN seed.owners o ON o.n = h.home",
    "RESET session_replication_role",
)


@dataclass(frozen=True)
class Scenario:
    name: str
    status: int
    requests: Sequence[bytes]


def encode(method: str, path: str, header: str = "", body: str = "") -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: benchmark", header]
    if body:
        lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
    return ("\r\n".join(line for line in lines if line) + "\r\n\r\n" + body).encode()


class Cluster:
    """PostgreSQL with normal durability, in a temporary directory."""

    def __init__(self, binaries: Path, directory: Path) -> None:
        self._binaries, self._data, self.log = binaries, directory / "data", directory / "log"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        # Fresh credentials for this isolated cluster. Pass the first line via a pipe, not a file.
        self._password = secrets.token_hex(32)
        self._run(
            "initdb",
            "-U",
            "postgres",
            "-A",
            "scram-sha-256",
            "--pwfile",
            "/dev/stdin",
            "-N",
            input_text=f"{self._password}\n",
        )
        options = {
            "port": self.port,
            "listen_addresses": "127.0.0.1",
            "unix_socket_directories": "",
            "shared_buffers": "512MB",
            "max_wal_size": "4GB",
            "shared_preload_libraries": "pg_stat_statements,auto_explain",
            "auto_explain.log_min_duration": "50ms",
        }
        with (self._data / "postgresql.conf").open("a") as file:
            file.writelines(f"{name} = '{value}'\n" for name, value in options.items())

    def _run(self, command: str, *arguments: str | Path, input_text: str | None = None) -> None:
        subprocess.run(
            [self._binaries / command, "-D", self._data, *arguments],
            input=input_text,
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def start(self) -> None:
        self._run("pg_ctl", "-w", "-l", self.log, "start")

    def stop(self) -> None:
        self._run("pg_ctl", "-m", "immediate", "stop")

    def url(self, login: str, database: str = DATABASE) -> str:
        return f"postgresql://{login}:{self._password}@127.0.0.1:{self.port}/{database}"

    def create_roles(self, connection: psycopg.Connection) -> None:
        connection.execute(
            sql.SQL(ROLES).format(
                password=sql.Literal(self._password), database=sql.Identifier(DATABASE)
            )
        )

    def slow_plans(self) -> list[str]:
        return re.findall(
            r"duration: [\d.]+ ms  plan:.*?(?=\n\d{4}-|\Z)", self.log.read_text(), re.S
        )


def migrate(cluster: Cluster) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=environment(cluster) | {"NAVIS_DIRECT_DATABASE_URL": cluster.url("navis_migrator")},
        check=True,
        stdout=subprocess.DEVNULL,
    )


def environment(cluster: Cluster) -> dict[str, str]:
    inherited = {k: v for k, v in os.environ.items() if not k.upper().startswith("NAVIS")}
    return inherited | {
        "NAVIS_ENVIRONMENT": "test",
        "NAVIS_DATABASE_URL": cluster.url("navis_api_1"),
        # Makes the server accept changes from sessions, which name this origin.
        "NAVIS_CORS_ALLOWED_ORIGINS": "https://benchmark.example",
        "NAVIS_CORS_ALLOW_CREDENTIALS": "true",
    }


@contextmanager
def serving(cluster: Cluster) -> Generator[tuple[int, int]]:
    """One server process: its port and process ID."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "navis.app.server"],
        env=environment(cluster) | {"NAVIS_PORT": str(port)},
        stdout=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health/ready").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.05)
        yield port, process.pid
    finally:
        process.terminate()
        process.wait()


def scenarios(connection: psycopg.Connection) -> list[Scenario]:
    """Every request belongs to a random caller, so caches of one row do not flatter the result."""
    connection.execute("SELECT setseed(0.5)")
    humans = connection.execute(
        "SELECT h.n, c.id, o.id FROM seed.humans h JOIN seed.credentials c USING (n) "
        "JOIN seed.organizations o ON o.n = h.home WHERE home > 1 ORDER BY random() LIMIT 2000"
    ).fetchall()
    agents = connection.execute(
        "SELECT a.n, a.credential, o.id FROM seed.agents a JOIN seed.organizations o ON o.n = home "
        "ORDER BY random() LIMIT 2000"
    ).fetchall()
    # Owners, and another member of the same organization whose role they change.
    pairs = connection.execute(
        "SELECT h.n, o.organization, (SELECT principal_id FROM memberships m "
        "WHERE m.organization_id = o.organization AND role = 'member' LIMIT 1) "
        "FROM seed.owners o JOIN seed.humans h ON h.id = o.id WHERE o.n > 1 AND EXISTS "
        "(SELECT FROM memberships m WHERE m.organization_id = o.organization AND role = 'member') "
        "ORDER BY random() LIMIT 500"
    ).fetchall()
    ((largest,),) = connection.execute("SELECT id FROM seed.organizations WHERE n = 1").fetchall()
    colleagues = connection.execute(
        "SELECT h.n, h.id FROM seed.humans h WHERE home = 1 ORDER BY random() LIMIT 500"
    ).fetchall()

    def session(n: int) -> str:
        return f"Cookie: __Host-navis_session={n:s>43}\r\nOrigin: https://benchmark.example"

    def bearer(kind: str, credential: UUID, n: int) -> str:
        return f"Authorization: Bearer navis_{kind}_{credential.hex}_{n:x>43}"

    def organization(company: UUID, path: str = "") -> str:
        return f"/v1/organizations/{company}{path}"

    def change(n: int, company: UUID, member: UUID) -> list[bytes]:
        path = organization(company, f"/members/{member}")
        return [
            encode("PATCH", path, session(n), json.dumps({"role": role}))
            for role in ("admin", "member")
        ]

    unknown = f"Authorization: Bearer navis_human_{'0' * 32}_{'A' * 43}"
    return [
        Scenario("no database: liveness", 200, [encode("GET", "/health/live")]),
        Scenario("refused: unknown credential", 401, [encode("GET", "/v1/identity", unknown)]),
        Scenario(
            "refused: another organization",
            403,
            [encode("GET", organization(pairs[0][1]), session(n)) for n, *_ in humans if n % 5],
        ),
        Scenario(
            "identity: human credential",
            200,
            [encode("GET", "/v1/identity", bearer("human", c, n)) for n, c, _ in humans],
        ),
        Scenario(
            "identity: agent credential",
            200,
            [encode("GET", "/v1/identity", bearer("agent", c, n)) for n, c, _ in agents],
        ),
        Scenario(
            "identity: session",
            200,
            [encode("GET", "/v1/identity", session(n)) for n, *_ in humans],
        ),
        Scenario(
            "organization: agent credential",
            200,
            [encode("GET", organization(o), bearer("agent", c, n)) for n, c, o in agents],
        ),
        Scenario(
            "organization: session",
            200,
            [encode("GET", organization(o), session(n)) for n, _, o in humans],
        ),
        Scenario(
            "own organizations: session",
            200,
            [encode("GET", "/v1/organizations", session(n)) for n, *_ in humans],
        ),
        Scenario(
            "50 members: small organization",
            200,
            [encode("GET", organization(o, "/members"), session(n)) for n, _, o in humans],
        ),
        Scenario(
            "50 members: largest organization",
            200,
            [
                encode("GET", organization(largest, f"/members?after={after}"), session(n))
                for n, after in colleagues
            ],
        ),
        Scenario(
            "change a role: many organizations",
            200,
            [request for pair in pairs for request in change(*pair)],
        ),
        Scenario("change a role: one organization", 200, change(*pairs[0])),
    ]


@dataclass
class Load:
    latencies: list[float]
    seconds: float
    errors: int


async def drive(ports: list[int], scenario: Scenario, clients: int, seconds: float) -> Load:
    """Each client sends its next request when the last one is answered."""
    latencies: list[float] = []
    errors = 0
    start = time.perf_counter()

    async def client(number: int) -> None:
        nonlocal errors
        choose = random.Random(number)  # noqa: S311, not for secrets
        reader, writer = await asyncio.open_connection("127.0.0.1", ports[number % len(ports)])
        while (sent := time.perf_counter()) - start < seconds:
            writer.write(choose.choice(scenario.requests))
            head = await reader.readuntil(b"\r\n\r\n")
            length = re.search(rb"content-length: (\d+)", head, re.I)
            await reader.readexactly(int(length[1]) if length else 0)
            latencies.append(time.perf_counter() - sent)
            errors += int(head[9:12]) != scenario.status
        writer.close()

    await asyncio.gather(*(client(number) for number in range(clients)))
    return Load(sorted(latencies), time.perf_counter() - start, errors)


def processor_seconds(process_ids: set[int]) -> tuple[float, float]:
    """Time used by the servers and by PostgreSQL, whose processes have a common ancestor."""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,time=,command="], capture_output=True, text=True, check=True
    )
    servers = postgres = 0.0
    for line in listing.stdout.splitlines():
        pid, _, used, command = line.split(None, 3)
        *hours, minutes, seconds = used.replace("-", ":").split(":")
        total = sum(int(part) * 60 ** (n + 2) for n, part in enumerate(reversed(hours)))
        total += int(minutes) * 60 + float(seconds)
        if int(pid) in process_ids:
            servers += total
        elif command.startswith("postgres:"):
            postgres += total
    return servers, postgres


def memory(process_ids: set[int]) -> int:
    """The largest resident size of a server, in MB."""
    pids = ",".join(map(str, process_ids))
    listing = subprocess.run(
        ["ps", "-o", "rss=", "-p", pids], capture_output=True, text=True, check=True
    )
    return max(map(int, listing.stdout.split())) // 1024


async def watch(connection: psycopg.Connection, samples: list[int]) -> None:
    """How many pooled connections hold a transaction or run a statement."""
    while True:
        ((busy,),) = connection.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE usename = 'navis_api_1' AND state <> 'idle'"
        ).fetchall()
        samples.append(busy)
        await asyncio.sleep(0.05)


def statements(connection: psycopg.Connection) -> tuple[int, float]:
    ((calls, milliseconds),) = connection.execute(
        "SELECT coalesce(sum(calls), 0)::bigint, coalesce(sum(total_exec_time), 0) "
        "FROM pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid "
        "WHERE rolname = 'navis_api_1'"
    ).fetchall()
    return calls, milliseconds


def percentile(values: list[float], share: float) -> float:
    return round(values[min(int(len(values) * share), len(values) - 1)] * 1000, 1)


def measure(
    connection: psycopg.Connection,
    servers: list[tuple[int, int]],
    scenario: Scenario,
    seconds: float,
) -> dict[str, Any]:
    ports, process_ids = [port for port, _ in servers], {pid for _, pid in servers}

    async def run(clients: int, seconds: float) -> tuple[Load, list[int]]:
        samples: list[int] = []
        watching = asyncio.create_task(watch(connection, samples))
        load = await drive(ports, scenario, clients, seconds)
        watching.cancel()
        return load, samples

    # Enough to open every pooled connection and to fill the caches.
    asyncio.run(run(16 * len(servers), 1))
    alone, _ = asyncio.run(run(1, max(seconds / 3, 1)))
    calls, milliseconds = statements(connection)
    used = processor_seconds(process_ids)
    busy, samples = asyncio.run(run(16 * len(servers), seconds))
    used = [
        after - before for before, after in zip(used, processor_seconds(process_ids), strict=True)
    ]
    after_calls, after_milliseconds = statements(connection)
    count = len(busy.latencies)
    return {
        "scenario": scenario.name,
        "alone_p50_ms": percentile(alone.latencies, 0.50),
        "alone_p99_ms": percentile(alone.latencies, 0.99),
        "requests_per_second": round(count / busy.seconds),
        "p50_ms": percentile(busy.latencies, 0.50),
        "p95_ms": percentile(busy.latencies, 0.95),
        "p99_ms": percentile(busy.latencies, 0.99),
        "requests": count + len(alone.latencies),
        "errors": busy.errors + alone.errors,
        "statements_per_request": round((after_calls - calls) / count, 1),
        "database_ms_per_request": round((after_milliseconds - milliseconds) / count, 2),
        "server_cpu_ms_per_request": round(used[0] * 1000 / count, 2),
        "postgres_cpu_ms_per_request": round(used[1] * 1000 / count, 2),
        "busy_connections": round(mean(samples), 1),
        "server_memory_mb": memory(process_ids),
    }


def usage(connection: psycopg.Connection) -> dict[str, tuple[int, int]]:
    """Per table: how often it was read in full, and through an index."""
    time.sleep(1.5)  # PostgreSQL reports these with a delay
    found = connection.execute(
        "SELECT relname, seq_scan, coalesce(idx_scan, 0) FROM pg_stat_user_tables "
        "WHERE schemaname = 'public'"
    )
    return {table: (full, indexed) for table, full, indexed in found}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--humans", type=int, default=100_000)
    parser.add_argument("--organizations", type=int, default=10_000)
    parser.add_argument("--agents", type=int, default=10_000)
    parser.add_argument("--processes", type=int, default=1, help="how many navis-api")
    parser.add_argument("--seconds", type=float, default=3, help="per scenario")
    parser.add_argument("--only", default="", help="scenarios whose name contains this")
    parser.add_argument("--postgres", type=Path, required=True, help="directory with initdb")
    options = parser.parse_args()
    size = {name: getattr(options, name) for name in ("humans", "organizations", "agents")}

    with ExitStack() as stack:
        directory = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="navis-benchmark-"))
        )
        cluster = Cluster(options.postgres, directory)
        cluster.start()
        stack.callback(cluster.stop)
        with psycopg.connect(cluster.url("postgres", "postgres"), autocommit=True) as connection:
            connection.execute(f"CREATE DATABASE {DATABASE}")
        connection = stack.enter_context(psycopg.connect(cluster.url("postgres"), autocommit=True))
        cluster.create_roles(connection)
        migrate(cluster)
        started = time.perf_counter()
        for statement in SEED:
            parameters = size if "%(" in statement else None
            connection.execute(statement, parameters)
        connection.execute("VACUUM ANALYZE")
        connection.execute("CHECKPOINT")
        ((bytes_used,),) = connection.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchall()
        report: dict[str, Any] = {
            "data": size | {"database_mb": bytes_used // 2**20},
            "processes": options.processes,
            "clients": 16 * options.processes,
        }
        print(f"seeded in {time.perf_counter() - started:.0f} s", file=sys.stderr)
        servers = [stack.enter_context(serving(cluster)) for _ in range(options.processes)]
        chosen = [item for item in scenarios(connection) if options.only in item.name]
        before = usage(connection)
        connection.execute("SELECT pg_stat_statements_reset()")
        report["results"] = [
            measure(connection, servers, scenario, options.seconds) for scenario in chosen
        ]
        after = usage(connection)
        report["table_reads"] = {
            table: {"full": after[table][0] - full, "indexed": after[table][1] - indexed}
            for table, (full, indexed) in before.items()
            if after[table] != (full, indexed)
        }
        report["unused_indexes"] = [
            name
            for (name,) in connection.execute(
                "SELECT indexrelname FROM pg_stat_user_indexes "
                "WHERE schemaname = 'public' AND idx_scan = 0 ORDER BY 1"
            )
        ]
        report["slowest_statements"] = [
            {"mean_ms": round(milliseconds, 2), "calls": calls, "statement": text}
            for text, calls, milliseconds in connection.execute(
                "SELECT left(regexp_replace(query, '\\s+', ' ', 'g'), 100), calls, mean_exec_time "
                "FROM pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid "
                "WHERE rolname = 'navis_api_1' ORDER BY mean_exec_time DESC LIMIT 6"
            )
        ]
        report["plans_over_50_ms"] = [
            plan for plan in cluster.slow_plans() if "seed." not in plan and "navis" in plan
        ][:3]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
