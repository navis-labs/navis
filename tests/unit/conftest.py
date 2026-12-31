from collections.abc import Iterator

import pytest

from tests.support.answers import Answer, answering


@pytest.fixture
def answer() -> Iterator[tuple[str, type[Answer]]]:
    with answering() as server:
        yield server
