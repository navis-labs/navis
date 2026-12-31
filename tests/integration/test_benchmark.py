"""Every scenario of the organization dataset, against the real application and database.

What must happen is written in `verification/datasets`, not here. The people log in, ask over HTTP
and get the answers that anyone would get.
"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Any, LiteralString

import httpx
import psycopg
import pytest

from tests.integration.test_access_matrix import state, succeed
from tests.support.oidc import another_browser
from tests.support.people import NAMES, Meet, Person, found, join
from verification.benchmark import (
    OPERATOR,
    ORGANIZATIONS,
    Outcome,
    Scenario,
    Step,
    agents_of,
    differences,
    fill,
    load,
    matches,
    summarize,
)

DATASET = load(Path(os.environ.get("BENCHMARK_DATASET", ORGANIZATIONS)))
WORLD = DATASET.world
SQL: dict[str, LiteralString] = {
    "suspend organization": "UPDATE organizations SET status = 'suspended' WHERE id = %s",
    "resume organization": "UPDATE organizations SET status = 'active' WHERE id = %s",
    "disable human": "UPDATE principals SET status = 'disabled' WHERE id = %s",
    "enable human": "UPDATE principals SET status = 'active' WHERE id = %s",
    "disable agent": "UPDATE principals SET status = 'disabled' WHERE id = %s",
    "enable agent": "UPDATE principals SET status = 'active' WHERE id = %s",
    "expire invitation": "UPDATE invitations SET expires_at = now() WHERE id = %s",
    "expire human credential": "UPDATE human_credentials SET expires_at = now() WHERE id = %s",
}


@pytest.fixture(scope="session")
def outcomes() -> Iterator[dict[str, list[Outcome]]]:
    """What every scenario did. Saved also if some of them failed, or did not run."""
    outcomes: dict[str, list[Outcome]] = {}
    yield outcomes
    if path := os.environ.get("BENCHMARK_RESULTS"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(summarize(DATASET, outcomes), indent=1) + "\n")


class World:
    """The organizations of the dataset, and everything that a scenario can name."""

    def __init__(self, meet: Meet, owner: psycopg.Connection) -> None:
        self.meet, self.owner = meet, owner
        self.names: dict[str, str] = {}  # what stands for an ID or a token in the dataset
        self.people: dict[str, Person] = {}
        self.latest: list[tuple[Any, ...]] | None = None  # what is stored, if that is known

    async def build(self, setup: tuple[str, ...]) -> None:
        accounts = [who for who, about in WORLD["people"].items() if about.get("has_account", True)]
        for who, person in zip(accounts, await self.meet.again(*accounts), strict=True):
            self.admit(who, person)
        with self.owner.pipeline():
            self.found_all()
        if "agents" in setup:
            await asyncio.gather(*(self.hire(*agent) for agent in agents_of(WORLD).items()))

    def found_all(self) -> None:
        for name, about in WORLD["organizations"].items():
            roles = about["members"]
            first, *others = sorted(roles, key=lambda who: roles[who] != "owner")
            self.names[name] = found(self.owner, self.people[first], about["name"])
            if about["kind"] != "shared":
                change = "UPDATE organizations SET kind = %s WHERE id = %s"
                self.owner.execute(change, [about["kind"], self.names[name]])
            for who in others:
                join(self.owner, self.names[name], self.people[who], roles[who])

    def admit(self, who: str, person: Person) -> None:
        self.people[who], self.names[who] = person, str(person.id)

    async def hire(self, name: str, about: dict[str, Any]) -> None:
        person, scope = self.people[about["registered_by"]], {"permissions": about["permissions"]}
        path = f"/{self.names[about['organization']]}/agents"
        agent = await succeed(person, "POST", path, name=about["name"], **scope)
        path = f"{path}/{agent['id']}/credentials"
        issued = await succeed(person, "POST", path, expires_in_seconds=3600, **scope)
        self.names |= {name: agent["id"], f"{name}.token": issued["token"]}

    @asynccontextmanager
    async def caller(self, actor: str) -> AsyncGenerator[httpx.AsyncClient]:
        if actor in self.people:
            yield self.people[actor].browser
            return
        first = next(iter(self.people.values())).browser
        async with another_browser(first) as client:
            if actor == "nobody":
                client.headers["Origin"] = first.headers["Origin"]
            else:
                client.headers["Authorization"] = f"Bearer {self.names[f'{actor}.token']}"
            yield client

    def secrets_of(self, step: Step) -> set[str]:
        """Whatever would tell of the organizations that this step is isolated from."""
        hidden = set(step.isolated_from)
        shared = {
            who
            for name, about in WORLD["organizations"].items()
            if name not in hidden
            for who in about["members"]
        }
        secrets: set[str] = set()
        for name in hidden:
            about = WORLD["organizations"][name]
            alone = about["members"].keys() - shared - {step.actor}
            secrets |= {about["name"], self.names[name]}
            secrets |= {self.names[who] for who in alone}
            secrets |= {WORLD["people"][who]["name"] for who in alone}
            for agent, details in about["agents"].items():
                secrets |= {str(details["name"]), self.names.get(agent, str(details["name"]))}
        return secrets

    async def check(self, step: Step) -> Outcome:
        before: list[tuple[Any, ...]] | None = None
        if step.is_refused or step.isolated_from:
            before = self.latest or state(self.owner)
        method, path = fill(step.does, self.names).split(" ", 1)
        async with self.caller(step.actor) as client:
            started = perf_counter()
            answer = await client.request(method, path, json=fill(step.body, self.names))
            waited = round((perf_counter() - started) * 1000)
        content: Any = answer.json() if answer.content else {}
        code = content.get("code") if answer.status_code >= 400 else None
        actual = f"{answer.status_code} {code}" if code else str(answer.status_code)
        problems = [] if matches(step.expected, actual) else ["the status or code differs"]
        if step.save and answer.is_success:
            self.names |= {step.save: content["id"]}
            if "token" in content:
                self.names[f"{step.save}.token"] = content["token"]
        if not problems and step.answer is not None:
            problems += differences(fill(step.answer, self.names), content)
        if any(text in answer.text for text in fill(list(step.absent), self.names)):
            problems.append("the answer contains a secret")
        if any(text in answer.text for text in self.secrets_of(step)):
            problems.append("the answer tells of another organization")
        if method != "GET":
            self.latest = None
        if before is not None:
            self.latest = after = state(self.owner)
            if not step.is_refused:  # only the others must stay as they are
                others = [self.names[name] for name in step.isolated_from]
                before, after = (
                    [row for row in rows if any(name in row[1] for name in others)]
                    for rows in (before, after)
                )
            if before != after:
                problems.append("something changed that must not")
        return Outcome(actual, tuple(problems), waited)


@pytest.fixture
def names(monkeypatch: pytest.MonkeyPatch) -> None:
    for who, about in WORLD["people"].items():
        monkeypatch.setitem(NAMES, who, about["name"])


@pytest.mark.usefixtures("names")
@pytest.mark.parametrize("scenario", DATASET.scenarios, ids=lambda scenario: scenario.id)
async def test_the_application_does_what_the_dataset_expects(
    meet: Meet, owner: psycopg.Connection, outcomes: dict[str, list[Outcome]], scenario: Scenario
) -> None:
    done = outcomes[scenario.id] = []
    world = World(meet, owner)
    await world.build(scenario.setup)
    for step in scenario.steps:
        match step.kind:
            case "login":
                world.latest = None
                world.admit(step.does, await meet(step.does, **step.claims))
            case "operator":
                world.latest = None
                changed = owner.execute(SQL[step.does], [fill(step.on, world.names)])
                assert changed.rowcount == 1
            case _:
                done.append(await world.check(step))
    unexpected = [
        (step.does, step.expected, outcome)
        for step, outcome in zip(scenario.checks, done, strict=True)
        if outcome.problems
    ]
    assert unexpected == []


def test_the_operator_can_do_everything_that_a_dataset_may_ask() -> None:
    assert SQL.keys() == OPERATOR
