"""Make a benchmark dataset from the Amazon Access Samples, a real and anonymized directory.

    uv run python -m verification.amazon_access FOLDER    # from the two raw files (4.8 GB)
    uv run python -m verification.amazon_access           # again from the sample in the repository

Three things stay apart. `people.csv` holds what the benchmark needs of the sampled people, under
numbers of its own. `world.json` is that in the terms of NavisLabs. `scenarios` are invented
operations, with the answers that the documentation of NavisLabs requires. Access in the source is
never taken as something that NavisLabs should allow.

The source is read line by line and never changed. It has no organizations with owners, no
invitations and no credentials. It has hosts, groups, departments and managers, for which NavisLabs
has nothing. Those are left out, not imitated.
"""

import argparse
import csv
import json
import resource
import sys
import time
from array import array
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import astuple, dataclass, fields
from datetime import datetime
from hashlib import blake2b, sha256
from itertools import pairwise
from pathlib import Path
from typing import Any

from verification.benchmark import ROOT, digest

TARGET = ROOT / "verification/datasets/amazon-access/v1"
MATRIX = "amzn-anon-access-samples-2.0.csv"
HISTORY = "amzn-anon-access-samples-history-2.0.csv"
SIZE = 100
ON_A_PAGE = 50  # members, unless a request asks for more
ON_A_CHECKLIST = 12  # requests in one scenario, because a test may take a minute

ATTRIBUTION = {
    "name": "Amazon Access Samples",
    "citation": "Montanez, K. (2011). Amazon Access Samples [Dataset]. UCI Machine Learning "
    "Repository. https://doi.org/10.24432/C5JW2K",
    "doi": "10.24432/C5JW2K",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
    "changes": [
        "This is an adaptation by NavisLabs, not the original, and not endorsed by its authors.",
        "Sampled: a fixed number of people, with each company and each group in proportion.",
        "Renumbered: people and companies have numbers of the sample, not the IDs of the source.",
        "Summarized: access is a group (joins without any, leaves if some was removed, returns if "
        "it was given again, otherwise stays) and a rank within the company.",
        "Left out: all other columns, every single access, and all dates.",
        "Invented: names, roles, operations and expected answers.",
    ],
}

Json = dict[str, Any]
Facts = tuple[int, int, int, int]


@dataclass(frozen=True, order=True)
class Record:
    """What the source says about someone. Only the sample is drawn from it, nothing is stored."""

    person_id: int
    company_id: int
    department_id: int
    access_entries: int  # in the snapshot
    history: str  # "none", "removed", or "returned": the same access was given again later

    @property
    def group(self) -> str:
        if self.access_entries == 0:
            return "joins"
        return {"none": "stays", "removed": "leaves", "returned": "returns"}[self.history]


@dataclass(frozen=True, order=True)
class Person:
    """What the repository holds about someone: no ID, department or number of the source."""

    key: str
    company: str
    group: str  # what happens to them in the benchmark, unless they run their organization
    access_rank: int  # in the sample of their company, 1 has most


# 1. From the raw files to one line for each person


def read_matrix(path: Path, counts: Counter[str], whole: Any) -> Iterator[Facts]:
    """The four projected facts of everyone.

    A line has 33,264 cells, of which all but twelve are `"0"` or `"1"`. These have one width, so
    the twelve are found without splitting the rest.
    """
    with path.open("rb", buffering=1 << 20) as source:
        header = source.readline()
        whole.update(header)
        names = header.rstrip(b"\r\n").split(b",")
        about = [i for i, name in enumerate(names) if name.startswith(b"PERSON_")]
        first, last = about[0], about[-1] + 1
        if len(about) != last - first or len(set(names)) != len(names):
            raise ValueError("the matrix does not have the expected columns")
        left, right = 4 * first, 4 * (len(names) - last)  # each cell with one comma
        wanted = [
            names.index(name) - first
            for name in (b"PERSON_ID", b"PERSON_COMPANY", b"PERSON_DEPTNAME")
        ]
        seen: set[int] = set()
        for line in source:
            whole.update(line)
            counts["people_rows"] += 1
            text = line.rstrip(b"\r\n")
            before, after = text[:left], text[-right:]
            middle = text[left : len(text) - right].split(b",")
            held = before.count(b'"1"') + after.count(b'"1"')
            cells = held + before.count(b'"0"') + after.count(b'"0"')
            if cells != len(names) - len(about) or len(middle) != len(about):
                counts["people_malformed"] += 1
                continue
            values = [middle[i] for i in wanted]
            if not all(value.isdigit() for value in values):
                counts["people_with_missing_values"] += 1
                continue
            person, company, department = map(int, values)
            if person in seen:
                counts["people_repeated"] += 1  # the first one counts
                continue
            seen.add(person)
            counts["people"] += 1
            counts["access_entries"] += held
            yield person, company, department, held


def _changes(path: Path) -> Iterator[list[str]]:
    with path.open(newline="", encoding="utf-8") as source:
        rows = csv.reader(source)
        if next(rows, None) != [
            "ACTION",
            "TARGET_NAME",
            "LOGIN",
            "REQUEST_DATE",
            "AUTHORIZATION_DATE",
        ]:
            raise ValueError("the history does not have the expected columns")
        yield from rows


def _is_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d %H:%M:%S")  # noqa: DTZ007
    except ValueError:
        return False
    return True


def read_history(path: Path, known: set[int], counts: Counter[str]) -> dict[int, str]:
    """Whose access was removed, and to whom the same access was given again afterwards.

    The file is not sorted, so it is read twice. Repeated lines do not change the result.
    """

    def usable() -> Iterator[tuple[str, tuple[int, int], str]]:
        for row in _changes(path):
            if (
                len(row) == 5
                and row[0] in {"add_access", "remove_access"}
                and row[1].isdigit()
                and row[2].isdigit()
                and _is_date(row[3])
            ):
                yield row[0], (int(row[2]), int(row[1])), row[3]

    lines = array("Q")
    for row in _changes(path):
        counts["history_rows"] += 1
        text = "\0".join(row).encode()
        lines.append(int.from_bytes(blake2b(text, digest_size=8).digest()))
        counts["history_without_authorization_date"] += len(row) == 5 and not _is_date(row[4])
    ordered = sorted(lines)
    counts["history_repeated"] = sum(a == b for a, b in pairwise(ordered))
    del lines, ordered

    removed: dict[tuple[int, int], str] = {}
    for action, access, when in usable():
        counts["history_usable"] += 1
        counts["history_of_unknown_people"] += access[0] not in known
        if action == "remove_access":
            removed[access] = min(when, removed.get(access, when))
    counts["history_malformed"] = counts["history_rows"] - counts["history_usable"]
    history = {person: "removed" for person, _ in removed}
    for action, access, when in usable():
        if action == "add_access" and access in removed and when > removed[access]:
            history[access[0]] = "returned"
    return history


def sample(people: Iterable[Record], size: int) -> list[Record]:
    """The same people every time, in the proportions of the source.

    Each company gets its share by largest remainder. Within a company, people are sorted by group
    and department, and taken at equal distances, so that both keep their proportions.
    """
    companies: dict[int, list[Record]] = defaultdict(list)
    for person in people:
        companies[person.company_id].append(person)
    total = sum(map(len, companies.values()))
    size = min(size, total)
    shares = {company: divmod(len(staff) * size, total) for company, staff in companies.items()}
    left = size - sum(whole for whole, _ in shares.values())
    rounded_up = sorted(shares, key=lambda c: (-shares[c][1], -len(companies[c]), c))[:left]
    chosen: list[Record] = []
    for company, staff in companies.items():
        number = shares[company][0] + (company in rounded_up)
        ordered = sorted(staff, key=lambda p: (p.group, p.department_id, p.person_id))
        chosen += [ordered[(2 * i + 1) * len(ordered) // (2 * number)] for i in range(number)]
    return sorted(chosen)


def reduce(records: list[Record]) -> list[Person]:
    """Number people and companies anew, in the order of their IDs in the source.

    One width for all, so that no name is a part of another one.
    """
    companies = sorted({record.company_id for record in records})
    by_access = sorted(records, key=lambda r: (-r.access_entries, r.person_id))
    ranks: Counter[int] = Counter()
    rank: dict[int, int] = {}
    for record in by_access:
        ranks[record.company_id] += 1
        rank[record.person_id] = ranks[record.company_id]
    return [
        Person(
            f"p{number:03}",
            f"c{companies.index(record.company_id) + 1:02}",
            record.group,
            rank[record.person_id],
        )
        for number, record in enumerate(sorted(records), 1)
    ]


def extract(folder: Path, size: int = SIZE) -> tuple[list[Person], Json]:
    counts: Counter[str] = Counter()
    whole = sha256()
    facts = list(read_matrix(folder / MATRIX, counts, whole))
    history = read_history(folder / HISTORY, {fact[0] for fact in facts}, counts)
    people = [Record(*fact, history.get(fact[0], "none")) for fact in facts]
    chosen = sample(people, size)
    with (folder / HISTORY).open("rb") as source:
        hashes = {MATRIX: whole.hexdigest(), HISTORY: _sha256(source)}

    def shares(of: list[Record]) -> Json:
        found = Counter(person.group for person in of)
        return {
            "people": len(of),
            "companies": len({person.company_id for person in of}),
            "percent": {g: round(100 * n / len(of), 1) for g, n in sorted(found.items())},
        }

    return reduce(chosen), {
        **ATTRIBUTION,
        "files": {
            name: {"bytes": (folder / name).stat().st_size, "sha256": hashes[name]}
            for name in (MATRIX, HISTORY)
        },
        "counts": dict(sorted(counts.items())),
        "all": shares(people),
        "sample": shares(chosen),
    }


def _sha256(source: Any) -> str:
    whole = sha256()
    while part := source.read(1 << 20):
        whole.update(part)
    return whole.hexdigest()


# 2. From the sample to the terms of NavisLabs, and to scenarios

IAM = "docs/architecture/identity-and-access.md#"
MEMBERS, INVITATIONS = f"{IAM}organizations-and-members", f"{IAM}invitations"
REQUESTS, MODEL, CREDENTIALS = (
    f"{IAM}from-a-request-to-a-query",
    f"{IAM}model",
    f"{IAM}human-credentials",
)
ERRORS = "docs/architecture/system-overview.md#platformerrors-error-contract"
ALL = "/v1/organizations"
REFUSED: Json = {"refused": True}
ENDED: Json = {"status": 401, "code": "invalid_credential"}
INVALID: Json = {"status": 422, "code": "validation_error"}


def appoint(people: list[Person]) -> dict[str, dict[str, str]]:
    """Invented: the source has no owners. Whoever holds most access owns the organization, and in
    one with at least five members the next one is its admin."""
    companies: dict[str, dict[str, str]] = {}
    for company in sorted({person.company for person in people}):
        staff = [person for person in people if person.company == company]
        by_access = sorted(staff, key=lambda p: p.access_rank)
        members = [p for p in by_access if p.group != "joins" or p is by_access[0]]
        roles = dict.fromkeys((p.key for p in members), "member")
        roles[members[0].key] = "owner"
        if len(members) >= 5:
            roles[members[1].key] = "admin"
        companies[company] = dict(sorted(roles.items()))
    return companies


def make_world(people: list[Person]) -> Json:
    return {
        "people": {p.key: {"name": f"Person {p.key[1:]}"} for p in people},
        "organizations": {
            company: {
                "name": f"Company {company[1:]}",
                "kind": "shared",
                "members": roles,
                "agents": {},
            }
            for company, roles in appoint(people).items()
        },
    }


def _ask(who: str, does: str, expect: int | Json, **more: Any) -> Json:
    """`body` is sent, `answer` must be in the answer."""
    expected = {"status": expect} if isinstance(expect, int) else dict(expect)
    if "answer" in more:
        expected["body"] = more.pop("answer")
    return {"as": who, "send": does, **more, "expect": expected}


def make_scenarios(people: list[Person]) -> dict[str, list[Json]]:
    companies = appoint(people)
    if max(map(len, companies.values())) >= ON_A_PAGE:
        raise ValueError("a directory of several pages needs scenarios that do not exist yet")
    names = list(companies)
    owner = {
        c: next(p for p, role in roles.items() if role == "owner") for c, roles in companies.items()
    }
    role_of = {person: role for roles in companies.values() for person, role in roles.items()}
    ordinary = [p for p in people if role_of.get(p.key, "member") == "member"]
    files: dict[str, list[Json]] = defaultdict(list)

    def path(company: str, rest: str = "") -> str:
        return f"{ALL}/{{{company}}}{rest}"

    def others(*but: str) -> list[str]:
        return [name for name in names if name not in but]

    def listed(company: str, role: str) -> Json:
        name = f"Company {company[1:]}"
        return {"items": [{"id": f"{{{company}}}", "name": name, "role": role}], "next": None}

    def directory(roles: dict[str, str]) -> Json:
        items = [
            {"id": f"{{{p}}}", "display_name": f"Person {p[1:]}", "role": r, "status": "active"}
            for p, r in roles.items()
        ]
        return {"items": items, "next": None}

    def add(kind: str, title: str, rule: str, steps: list[Json]) -> None:
        name = f"{kind.replace('-', '.')}.{len(files[kind]) + 1:02}"
        files[kind].append({"id": name, "title": title, "rule": rule, "steps": steps})

    def add_all(kind: str, title: str, rule: str, steps: list[Json]) -> None:
        for start in range(0, len(steps), ON_A_CHECKLIST):
            add(kind, title, rule, steps[start : start + ON_A_CHECKLIST])

    add_all(
        "iam-identity",
        "Everyone is recognized as themselves",
        "docs/architecture/clients.md#one-identity-contract",
        [
            _ask(
                p.key,
                "GET /v1/identity",
                200,
                answer={
                    "id": f"{{{p.key}}}",
                    "type": "human",
                    "display_name": f"Person {p.key[1:]}",
                    "access": None,
                },
            )
            for p in people
        ],
    )
    add_all(
        "iam-membership",
        "Everyone finds the organization that they are a member of, and no other",
        MEMBERS,
        [
            _ask(
                p.key,
                f"GET {ALL}",
                200,
                isolated_from=others(p.company),
                answer=listed(p.company, role_of[p.key]),
            )
            if p.key in role_of
            else _ask(
                p.key, f"GET {ALL}", 200, isolated_from=names, answer={"items": [], "next": None}
            )
            for p in people
        ],
    )

    authorization: list[Json] = []
    for p in people:
        role = role_of.get(p.key)
        if role is None:  # works there, but was never admitted
            authorization.append(
                _ask(p.key, f"GET {path(p.company)}", REFUSED, isolated_from=[p.company])
            )
            continue
        invitations = f"GET {path(p.company, '/invitations')}"
        if role == "member":
            authorization.append(_ask(p.key, invitations, REFUSED))
        else:
            authorization.append(_ask(p.key, invitations, 200, answer={"items": [], "next": None}))
        if role != "owner":
            higher = {"role": "owner" if role == "admin" else "admin"}
            does = f"PATCH {path(p.company, f'/members/{{{p.key}}}')}"
            authorization.append(_ask(p.key, does, REFUSED, body=higher))
    add_all("iam-authorization", "Everyone may do what their role allows", MODEL, authorization)

    isolation: list[Json] = []
    for p in people:
        other = names[(names.index(p.company) + 1) % len(names)]
        isolation.append(
            _ask(p.key, f"GET {path(other, '/members')}", REFUSED, isolated_from=[other])
        )
        if role_of.get(p.key) == "owner":
            stranger = f"/members/{{{owner[other]}}}"
            for company in (other, p.company):  # through their organization, and through one's own
                does = f"PATCH {path(company, stranger)}"
                leave = {"status": "removed"}
                isolation.append(_ask(p.key, does, REFUSED, body=leave, isolated_from=[other]))
    add_all("iam-isolation", "Nobody reaches another organization", REQUESTS, isolation)

    add_all(
        "iam-consistency",
        "The directory of every organization is complete and has nobody else",
        MEMBERS,
        [
            _ask(
                owner[c],
                f"GET {path(c, '/members')}",
                200,
                isolated_from=others(c),
                answer=directory(roles),
            )
            for c, roles in companies.items()
        ],
    )

    def invite(p: Person) -> list[Json]:
        body = {"role": "member", "user_id": f"{{{p.key}}}"}
        offer = f"offer_{p.key}"
        does = f"POST {path(p.company, '/invitations')}"
        token = {"token": f"{{{offer}.token}}"}
        joined = {"id": f"{{{p.company}}}", "role": "member"}
        return [
            _ask(owner[p.company], does, 201, body=body, save=offer),
            _ask(p.key, "POST /v1/invitations/accept", 200, body=token, answer=joined),
        ]

    def change(p: Person, status: str) -> Json:
        does = f"PATCH {path(p.company, f'/members/{{{p.key}}}')}"
        answer = {"id": f"{{{p.key}}}", "role": "member", "status": status}
        return _ask(owner[p.company], does, 200, body={"status": status}, answer=answer)

    def key(p: Person) -> Json:
        body: Json = {"permissions": ["organization:read"], "expires_in_seconds": 3600}
        return _ask(p.key, f"POST {path(p.company, '/credentials')}", 201, body=body, save="laptop")

    for p in ordinary:
        here = f"GET {path(p.company)}"
        away = others(p.company)
        match p.group:
            case "joins":
                steps = [
                    _ask(p.key, here, REFUSED, isolated_from=[p.company]),
                    *invite(p),
                    _ask(
                        p.key,
                        f"GET {ALL}",
                        200,
                        isolated_from=away,
                        answer=listed(p.company, "member"),
                    ),
                ]
                add("iam-lifecycle", "Someone without access joins", INVITATIONS, steps)
            case "returns":
                steps = [
                    key(p),
                    change(p, "suspended"),
                    _ask(p.key, here, REFUSED, isolated_from=[p.company]),
                    _ask("laptop", here, ENDED),
                    change(p, "active"),
                    _ask(p.key, here, 200, answer={"role": "member"}),
                    _ask("laptop", here, ENDED),
                ]
                title = "Someone is suspended and returns, but their credential does not"
                add("iam-lifecycle", title, CREDENTIALS, steps)
            case "leaves":
                left = {q: r for q, r in companies[p.company].items() if q != p.key}
                again = f"PATCH {path(p.company, f'/members/{{{p.key}}}')}"
                steps = [
                    key(p),
                    change(p, "removed"),
                    _ask("laptop", here, ENDED),
                    _ask(
                        p.key,
                        f"GET {ALL}",
                        200,
                        isolated_from=names,
                        answer={"items": [], "next": None},
                    ),
                    _ask(owner[p.company], again, REFUSED, body={"status": "active"}),
                    _ask(
                        owner[p.company],
                        f"GET {path(p.company, '/members')}",
                        200,
                        answer=directory(left),
                    ),
                ]
                add("iam-lifecycle", "Someone is removed for good", MEMBERS, steps)
            case _:
                pass

    # Several changes in one organization, and then its directory
    largest = sorted(names, key=lambda c: (-len(companies[c]), c))[:3]
    for company in largest:
        roles = dict(companies[company])
        steps: list[Json] = []
        for p in [p for p in ordinary if p.company == company]:
            if len(steps) + 2 > ON_A_CHECKLIST:
                break
            if p.group == "joins":
                steps += invite(p)
                roles[p.key] = "member"
            elif p.group == "returns":
                steps += [change(p, "suspended"), change(p, "active")]
            elif p.group == "leaves":
                steps.append(change(p, "removed"))
                del roles[p.key]
        read = f"GET {path(company, '/members')}"
        steps.append(
            _ask(
                owner[company],
                read,
                200,
                isolated_from=others(company),
                answer=directory(dict(sorted(roles.items()))),
            )
        )
        title = "After several people have joined, returned or left, the directory is right"
        add("iam-consistency", title, MEMBERS, steps)

    first, boss = largest[0], owner[largest[0]]
    raw_company, raw_person = str(int(first[1:])), str(int(boss[1:]))
    invited = f"POST {path(first, '/invitations')}"
    credential: Json = {"permissions": ["PERMGROUP_1"], "expires_in_seconds": 3600}
    unknown = f"{ALL}/00000000-0000-4000-8000-{int(first[1:]):012}"
    add(
        "platform-input",
        "IDs, columns and permissions of the source mean nothing here, and are refused",
        ERRORS,
        [
            _ask(boss, f"GET {ALL}/{raw_company}", INVALID),
            _ask(boss, f"GET {unknown}", REFUSED),
            _ask(
                boss,
                f"PATCH {path(first, f'/members/{raw_person}')}",
                INVALID,
                body={"role": "admin"},
            ),
            _ask(boss, invited, INVALID, body={"role": "member", "user_id": raw_person}),
            _ask(boss, invited, INVALID, body={"role": "manager", "user_id": f"{{{boss}}}"}),
            _ask(
                boss,
                f"PATCH {path(first)}",
                INVALID,
                body={"name": "Company", "PERSON_ROLLUP_1": "2"},
            ),
            _ask(boss, f"POST {path(first, '/credentials')}", INVALID, body=credential),
            _ask(
                boss,
                f"POST {path(first, '/agents')}",
                INVALID,
                body={"name": "Importer", "permissions": ["SYSTEM_SUPPORT_1"]},
            ),
        ],
    )
    return dict(files)


# 3. Files


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def write(target: Path, people: list[Person], source: Json) -> str:
    """Everything that follows from the sample. Returns the digest."""
    (target / "scenarios").mkdir(parents=True, exist_ok=True)
    for old in (target / "scenarios").glob("*.json"):
        old.unlink()
    with (target / "people.csv").open("w", newline="", encoding="utf-8") as file:
        rows = csv.writer(file, lineterminator="\n")
        rows.writerow(field.name for field in fields(Person))
        rows.writerows(astuple(person) for person in people)
    _save(target / "source.json", json.dumps(source, indent=2))
    world = make_world(people)
    parts = [
        f'  "{part}": {{\n'
        + ",\n".join(f"    {_dump(name)}: {_dump(about)}" for name, about in world[part].items())
        + "\n  }"
        for part in ("people", "organizations")
    ]
    _save(target / "world.json", "{\n" + ",\n".join(parts) + "\n}")
    for name, scenarios in make_scenarios(people).items():
        layer, capability = name.split("-", 1)
        texts = [
            "    {\n"
            + "".join(f'      "{k}": {_dump(s[k])},\n' for k in ("id", "title", "rule"))
            + '      "steps": [\n'
            + ",\n".join(f"        {_dump(step)}" for step in s["steps"])
            + "\n      ]\n    }"
            for s in scenarios
        ]
        head = f'{{\n  "layer": "{layer}",\n  "capability": "{capability}",\n  "scenarios": [\n'
        _save(target / f"scenarios/{name}.json", head + ",\n".join(texts) + "\n  ]\n}")
    found = digest(target)
    about = {
        "name": "amazon-access" + ("" if len(people) == SIZE else f"-{len(people)}"),
        "version": "1.1.0",
        "synthetic": False,
        "source": f"{source['name']} (UCI, doi:{source['doi']}, {source['license']})",
        "about": "People and companies are real and anonymized. Roles, operations and expected "
        "answers are invented, and follow the documentation of NavisLabs, never the access in the "
        "source. Made by verification/amazon_access.py.",
        "digest": found,
    }
    _save(target / "dataset.json", json.dumps(about, indent=2))
    return found


def _save(path: Path, text: str) -> None:
    path.write_text(text + "\n", encoding="utf-8")


def read_sample(target: Path) -> tuple[list[Person], Json]:
    with (target / "people.csv").open(newline="", encoding="utf-8") as file:
        people = [
            Person(row["key"], row["company"], row["group"], int(row["access_rank"]))
            for row in csv.DictReader(file)
        ]
    return people, json.loads((target / "source.json").read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Make the external benchmark dataset.")
    parser.add_argument("folder", type=Path, nargs="?", help="where the two raw files are")
    parser.add_argument("--target", type=Path, default=TARGET)
    parser.add_argument("--size", type=int, default=SIZE, help="how many people")
    args = parser.parse_args()
    started = time.monotonic()
    people, source = extract(args.folder, args.size) if args.folder else read_sample(args.target)
    found = write(args.target, people, source)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1 << 20 if sys.platform == "darwin" else 1 << 10
    )
    sys.stdout.write(
        f"{len(people)} people, digest {found}, {time.monotonic() - started:.1f} s, "
        f"peak {peak:.0f} MB\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
