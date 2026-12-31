"""The external dataset holds what the source says, and is made the same way every time."""

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from verification.amazon_access import (
    HISTORY,
    MATRIX,
    TARGET,
    Person,
    Record,
    appoint,
    extract,
    make_scenarios,
    make_world,
    read_sample,
    reduce,
    sample,
    write,
)
from verification.benchmark import load

HEADER = "HOST_1,PERMGROUP_2,PERSON_COMPANY,PERSON_DEPTNAME,PERSON_ID,SYSTEM_SUPPORT_3"
CHANGES = "ACTION,TARGET_NAME,LOGIN,REQUEST_DATE,AUTHORIZATION_DATE"

type Raw = Callable[[list[str], list[str]], Path]


@pytest.fixture
def raw(tmp_path: Path) -> Raw:
    def make(people: list[str], changes: list[str]) -> Path:
        (tmp_path / MATRIX).write_text("\n".join([HEADER, *people]) + "\n")
        (tmp_path / HISTORY).write_text("\n".join([CHANGES, *changes]) + "\n")
        return tmp_path

    return make


def test_every_line_is_used_or_counted(raw: Raw) -> None:
    people, source = extract(
        raw(
            [
                '"1","0",7,70,1,"1"',
                '"0","0",7,70,2,"0"',
                '"0","1",7,70,3,"0"',
                '"0","1",7,70,3,"0"',  # the same person again
                '"0","1",7,,4,"0"',  # no department
                '"0","1",7,70,5',  # a cell is missing
                '"0","2",7,70,6,"0"',  # not a yes or no
            ],
            [
                "add_access,9,1,2010-01-03 00:00:00,33270",
                "remove_access,9,1,2010-01-02 00:00:00,2010-01-02 00:00:00",
                "add_access,9,3,2010-01-01 00:00:00,2010-01-01 00:00:00",
                "remove_access,9,3,2010-01-02 00:00:00,2010-01-02 00:00:00",
                "remove_access,9,3,2010-01-02 00:00:00,2010-01-02 00:00:00",
                "remove_access,9,99,2010-01-02 00:00:00,2010-01-02 00:00:00",
                "remove_access,9,2,yesterday,2010-01-02 00:00:00",
                "lend_access,9,2,2010-01-02 00:00:00,2010-01-02 00:00:00",
                "remove_access,9",
            ],
        )
    )
    assert people == [
        Person("p001", "c01", "returns", 1),  # although the file has the return first
        Person("p002", "c01", "joins", 3),
        Person("p003", "c01", "leaves", 2),
    ]
    assert source["counts"] == {
        "access_entries": 3,
        "history_malformed": 3,
        "history_of_unknown_people": 1,
        "history_repeated": 1,
        "history_rows": 9,
        "history_usable": 6,
        "history_without_authorization_date": 1,
        "people": 3,
        "people_malformed": 2,
        "people_repeated": 1,
        "people_rows": 7,
        "people_with_missing_values": 1,
    }


@pytest.mark.parametrize("changed", [MATRIX, HISTORY])
def test_a_file_with_other_columns_is_refused(raw: Raw, changed: str) -> None:
    folder = raw([], [])
    (folder / changed).write_text("PERSON_ID,NAME,PERSON_COMPANY\n")
    with pytest.raises(ValueError, match="expected columns"):
        extract(folder)


def test_a_sample_keeps_the_proportions() -> None:
    people = [
        Record(i, 1 if i < 600 else 2 if i < 900 else 3, i % 7, i % 5, "none") for i in range(1000)
    ]
    chosen = sample(reversed(people), 50)
    assert chosen == sample(people, 50)
    assert Counter(person.company_id for person in chosen) == {1: 30, 2: 15, 3: 5}
    assert Counter(person.group for person in chosen) == {"stays": 40, "joins": 10}
    assert len(sample(people[:3], 50)) == 3


def test_every_organization_has_one_owner_and_admits_only_who_has_access() -> None:
    records = [Record(i, 1, 1, i, "none") for i in range(6)] + [Record(9, 2, 1, 0, "none")]
    assert appoint(reduce(records)) == {
        "c01": {
            "p002": "member",
            "p003": "member",
            "p004": "member",
            "p005": "admin",
            "p006": "owner",
        },
        "c02": {"p007": "owner"},
    }


def test_the_sample_has_numbers_of_its_own() -> None:
    records = [
        Record(35000, 33296, 33553, 5, "none"),
        Record(34000, 33296, 33553, 5, "removed"),
        Record(36000, 33290, 33553, 9, "none"),
    ]
    assert reduce(records) == [
        Person("p001", "c02", "leaves", 1),
        Person("p002", "c02", "stays", 2),
        Person("p003", "c01", "stays", 1),
    ]


def test_a_larger_sample_needs_scenarios_with_pages() -> None:
    with pytest.raises(ValueError, match="several pages"):
        make_scenarios(reduce([Record(i, 1, 1, 1, "none") for i in range(50)]))


def test_the_dataset_follows_from_the_sample(tmp_path: Path) -> None:
    people, source = read_sample(TARGET)
    write(tmp_path, people, source)
    names = [path.relative_to(TARGET) for path in TARGET.rglob("*") if path.is_file()]
    assert len(names) == 11
    for name in names:
        assert (tmp_path / name).read_bytes() == (TARGET / name).read_bytes(), name


def test_the_dataset_names_its_source_and_keeps_policy_apart() -> None:
    dataset = load(TARGET)
    source = json.loads((TARGET / "source.json").read_text())
    assert dataset.source is not None
    assert source["doi"] in dataset.source
    assert "CC BY 4.0" in dataset.source
    assert source["doi"] in source["citation"]
    assert source["license_url"] == "https://creativecommons.org/licenses/by/4.0/"
    assert source["changes"]
    people, _ = read_sample(TARGET)
    assert dataset.world == make_world(people)
    header = (TARGET / "people.csv").read_text().splitlines()[0]
    assert header == "key,company,group,access_rank"
