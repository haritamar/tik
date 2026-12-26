"""`pytest --part=N/M`: one of M parts of the tests, for CI to run side by side (#474).

A pytest plugin (tests/conftest.py loads it). The parts are cut from the sorted ids of the selected
tests, so the M runs agree on them whatever order each machine collects in, and every test is in
exactly one part, a new one too. Taking every M-th spreads a slow file's tests, which sort next to
each other, over the parts. Give the value with `=`: until the conftest that loads this is read,
pytest takes a separate value for a path.
"""

import re
from collections.abc import Collection, Generator

import pytest


def parse(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"([0-9]+)/([0-9]+)", value)
    if match is None or not 1 <= int(match[1]) <= int(match[2]):
        raise pytest.UsageError(f"--part takes N/M, with N from 1 to M: {value!r}")
    return int(match[1]), int(match[2])


def ids_of_part(ids: Collection[str], number: int, total: int) -> set[str]:
    return set(sorted(set(ids))[number - 1 :: total])


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--part", metavar="N/M", help="run only the N-th of M parts of the tests")


def pytest_configure(config: pytest.Config) -> None:
    if (value := config.getoption("part")) is not None:
        parse(value)  # a wrong one stops the run before anything is collected


@pytest.hookimpl(wrapper=True)  # after every other plugin, so `-m` and `-k` have picked already
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> Generator[None]:
    yield
    value = config.getoption("part")
    if value is None:
        return
    chosen = ids_of_part([item.nodeid for item in items], *parse(value))
    left_out = [item for item in items if item.nodeid not in chosen]
    items[:] = [item for item in items if item.nodeid in chosen]
    config.hook.pytest_deselected(items=left_out)
