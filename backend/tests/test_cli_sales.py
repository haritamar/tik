"""`tik import FILE` with the Tax Authority's deals export. Invented data."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from tik.access import create_portfolio, local_user
from tik.cli import main
from tik.config import get_settings
from tik.db import lock
from tik.db.enums import Occupancy, PropertyValueKind
from tik.db.migrate import migrate
from tik.db.models import Portfolio, PropertyValue
from tik.db.session import open_database
from tik.ingest import cli_sales
from tik.properties import Value, add_property

from .synthetic import make_synthetic as ms


@pytest.fixture
def add() -> Callable[..., int]:
    """Adds a property to the portfolio "Dana" and gives its id."""
    settings = get_settings()
    migrate(settings)

    def make(name: str, **details: Any) -> int:
        db = open_database(settings)
        with db.sessions() as session:
            portfolio = session.scalar(select(Portfolio))
            if portfolio is None:
                portfolio = create_portfolio(session, local_user(session), Portfolio(name="Dana"))
            first = Value(date(2023, 1, 1), D(1_000_000), PropertyValueKind.PURCHASE)
            given = {"country": "IL", "area_sqm": D(70), "city": "Haifa"} | details
            made = add_property(session, portfolio, name=name, occupancy=Occupancy.RENTED,
                                first=first, today=date(2024, 1, 1), index_series=None,
                                **given)  # fmt: skip
            session.commit()
            ident = made.account_id
        db.close()
        return ident

    return make


def saved() -> list[tuple[int, D]]:
    db = open_database(get_settings())
    with db.sessions() as session:
        found = [
            (v.account_id, v.amount)
            for v in session.scalars(select(PropertyValue))
            if v.kind is PropertyValueKind.COMPARABLE_SALES
        ]
    db.close()
    return found


def use(
    tmp_path: Path, *answers: str, data: bytes | None = None, **options: Any
) -> tuple[int, str]:
    """Runs the import with these answers; what it asked is in the text too."""
    path = tmp_path / "deals.xls"
    path.write_bytes(data or ms.tax_deals_xls())
    said: list[str] = []
    left = list(answers)

    def ask(question: str) -> str:
        said.append(question)
        return left.pop(0)

    yes = options.pop("yes", False)
    done = cli_sales.run([path], "Dana", get_settings(), ask, said.append, yes, **options)
    assert left == [], "asked less than expected"
    return done, "\n".join(said)


def test_the_property_in_the_files_city_is_suggested_and_every_check_asked(
    tmp_path: Path, add: Callable[..., int]
) -> None:
    home = add("Home", street="Other 1")
    add("Far", city="Acre")
    done, said = use(tmp_path, "y", "y", "y", "y")
    assert done == 1 and saved() == [(home, D(1_470_000))]
    for line in (
        "6 sale(s) from 10 row(s), in חיפה; 3 joined from several rows",
        "the search was for: דירה",
        "דירת גן (1); check that they are like the property",
        "The only property in the file's city is Home",
        "the search was of the street הדוגמה; Home is at Other 1",
        "sale 4 (10/09/2023, 73 m2) is of a part of the home",
        "sale 5 (15/01/2024, 80 m2) has a price per m2 far below the others'. Use it anyway?",
        "the whole home is 400,000 by one and 1,600,000 by another. Use it anyway?",
        "sale 6 (07/07/2024, 75 m2) was put at 1,720,000 by the Tax Authority",
        "Home by these sales: 1,470,000 ILS, between 1,396,500 and 1,543,500",
        "1 of 1 file(s) of sales used",
    ):
        assert line in said, line


def test_sales_in_the_building_are_listed_first_and_the_home_itself_asked_about(
    tmp_path: Path, add: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    home = str(add("Home", city="Be'er Sheva"))
    data = ms.tax_deals_xls(ms.BUILDING_DEALS)
    said = use(tmp_path, "y", "n", data=data)[1]
    assert "give the property its block and parcel" in said

    def parcel(*argv: str) -> tuple[int, str]:
        code = main(["property", "--portfolio", "Dana", *argv])
        return code, capsys.readouterr().out

    assert "--parcel, such as" in parcel("parcel", home)[1]
    assert parcel("parcel", "99", "--parcel", "1-2") == (1, "no property 99 for Dana\n")
    assert parcel("parcel", home, "--parcel", "990001")[0] == 1
    code, out = parcel("parcel", home, "--parcel", "990001/0012/005")
    assert code == 0 and "parcel 990001-12-5" in out
    done, said = use(tmp_path, "y", "y", "y", data=data)
    assert done == 1 and "2 in the same building, listed first" in said
    assert "sale 2 (14/03/2024, 64 m2) has the property's own block, parcel and sub-parcel" in said
    odd = [[r[0].split("-")[0], *r[1:]] for r in ms.BUILDING_DEALS]
    said = use(tmp_path, "y", "n", data=ms.tax_deals_xls(odd))[1]
    assert "0 in the same building\n" in said and "parcel of 4 can't be read" in said
    code, out = parcel("parcel", home, "--parcel", "none")
    assert code == 0 and "parcel" not in out
    add_one = ["--date", "01/01/2023", "--amount", "900000", "--use", "rented", "--city", "Haifa"]
    code, out = parcel("add", "New", "--country", "IL", "--parcel", "10001-20", *add_one)
    assert code == 0 and "parcel 10001-20" in out
    code, out = parcel("add", "Bad", "--country", "IL", "--parcel", "x", *add_one)
    assert code == 1 and "Bad" not in parcel("list")[1]


def test_a_no_saves_nothing(tmp_path: Path, add: Callable[..., int]) -> None:
    add("Home")
    assert "not approved; correct the sales" in use(tmp_path, "y", "")[1]
    assert "skipped: not approved" in use(tmp_path, "y", "y", "y", "n")[1]
    assert "needs an answer" in use(tmp_path, yes=True)[1]
    assert saved() == []


def test_which_property_is_asked_when_the_city_doesnt_tell(
    tmp_path: Path, add: Callable[..., int]
) -> None:
    far, unsaid = add("Far", city="Acre"), add("Unsaid", city=None)
    plain = ms.tax_deals_xls(ms.DEALS[:6])
    done, said = use(tmp_path, str(far), "y", "y", data=plain)
    assert done == 1 and f"Which property are the sales for ({far} Far, {unsaid} Unsaid)?" in said
    assert "the sales are in חיפה, and Far is in Acre. Use it anyway?" in said
    done, said = use(tmp_path, data=plain, yes=True, account_id=unsaid)
    assert done == 1 and "Unsaid has no city" in said
    assert [i for i, _ in saved()] == [far, unsaid]
    assert "no property was chosen" in use(tmp_path, "99")[1]
    assert "name it with --account" in use(tmp_path, yes=True)[1]
    assert "isn't a property in Israel" in use(tmp_path, account_id=999)[1]


def test_rows_kept_apart_are_asked_about(tmp_path: Path, add: Callable[..., int]) -> None:
    add("Home")
    twice = [*ms.DEALS[:6], [*ms.DEALS[0][:2], "1,500,000", "1,500,000", *ms.DEALS[0][4:]]]
    data = ms.tax_deals_xls(twice).replace("מספר תוצאות".encode(), b"")
    said = use(tmp_path, "y", "n", data=data)[1]
    assert "each is a sale (10001-0020-003 on 12/05/2024). Use it anyway?" in said
    assert "the file doesn't say how many results it has" in said


def test_what_stops_the_file(tmp_path: Path, add: Callable[..., int]) -> None:
    add("Abroad", country="US")
    assert "no property in Israel" in use(tmp_path)[1]
    add("Home", area_sqm=None)
    assert "comparing needs the property's own area" in use(tmp_path, "y")[1]
    add("Small", city="Acre")
    few = ms.tax_deals_xls([ms.DEALS[0], [*ms.DEALS[9][:8], "", "3"]])
    done, said = use(tmp_path, "y", data=few, account_id=3)
    assert done == 0 and "at least three sales" in said and "1 left out" in said
    assert "isn't the Tax Authority's" in use(tmp_path, data=b"x")[1]


def test_the_command_knows_the_file(
    tmp_path: Path, add: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    home = add("Home")
    path = tmp_path / "deals.xls"
    path.write_bytes(ms.tax_deals_xls(ms.DEALS[:6]))
    assert main(["import", str(path)]) == 2
    assert main(["import", str(path), "--portfolio", "Dana", "--yes"]) == 0
    assert saved() == [(home, D(1_540_000))]
    assert not cli_sales.is_sales_file(tmp_path / "none.xls")
    lock_path = get_settings().lock_path
    lock.acquire(lock_path, lock.LockInfo("another-machine", 1))
    with pytest.raises(SystemExit, match="in use on another-machine"):
        use(tmp_path)
    lock_path.unlink()
    with pytest.raises(SystemExit, match="no portfolio named"):
        main(["import", str(path), "--portfolio", "Nobody"])
