"""Which security each name in an import's file was matched to (#240): kept right by a commit, a
merge, a replaced import and a deleted portfolio, and worked out from the saved rows where it is
missing. What a rebuild does with it is in `test_rebuild_matches.py`. The random
sequences (`test_matching_random.py`) check both."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, text

from tik.db.enums import PriceUnit
from tik.db.models import Import, ImportSecurity, Portfolio, Security, Transaction
from tik.demo.delete import delete_portfolio
from tik.importers.base import SecurityRef
from tik.ingest.merge_securities import merge_security
from tik.ingest.rebuild import rebuild
from tik.ingest.stored_matches import Name, incomplete, name_of

from .test_claims import BY_ISIN, BY_NUMBER, ISIN, Desk, desk

__all__ = ["desk"]  # the fixture

pytestmark = pytest.mark.postgres

USD = replace(BY_ISIN, symbol="FND", key="FND", currency="USD")
ILS = replace(USD, currency="ILS", price_unit=PriceUnit.AGOROT)


def stored(desk: Desk) -> set[tuple[int, Name, int]]:
    desk.session.expire_all()
    rows = desk.session.scalars(select(ImportSecurity)).all()
    found = {(row.import_id, name_of(row), row.security_id) for row in rows}
    assert len(found) == len(rows)
    return found


def name(ref: SecurityRef) -> Name:
    return Name(ref.key, ref.isin, ref.symbol, ref.currency, ref.price_unit, ref.kind)


def forget(desk: Desk) -> None:
    desk.session.execute(delete(ImportSecurity))
    desk.session.commit()


def fill(desk: Desk) -> set[tuple[int, Name, int]]:
    for portfolio in (desk.first, desk.second):
        desk.service(portfolio).fill_matches()
    desk.session.commit()
    return stored(desk)


def by_currency(desk: Desk) -> dict[str | None, int]:
    return {s.currency: s.id for s in desk.session.scalars(select(Security))}


@pytest.mark.parametrize("trades", [True, False])
def test_a_commit_stores_each_name(desk: Desk, trades: bool) -> None:
    """Also of two listings with the same figures, whatever the file says twice."""
    said = [USD, ILS, USD] if trades else [USD, ILS]
    service, imp_id = desk.stage(desk.first, *said, trades=trades)
    service.preview(imp_id)
    assert stored(desk) == set()  # nothing before it is saved
    service.commit(imp_id)
    desk.session.commit()
    on = by_currency(desk)
    expected = {(imp_id, name(USD), on["USD"]), (imp_id, name(ILS), on["ILS"])}
    assert on["USD"] != on["ILS"]
    assert stored(desk) == expected
    forget(desk)
    assert fill(desk) == expected


def test_a_merge_moves_every_portfolios(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_ISIN)
    [first, second] = desk.session.scalars(select(Import.id).order_by(Import.id))
    number = desk.number()
    other = desk.session.scalars(select(Security).where(Security.isin == ISIN)).one()
    assert stored(desk) == {
        (first, name(BY_NUMBER), number.id),
        (second, name(BY_ISIN), other.id),
    }
    merge_security(desk.session, other, number)
    number.isin = ISIN
    desk.session.commit()
    expected = {(first, name(BY_NUMBER), number.id), (second, name(BY_ISIN), number.id)}
    assert stored(desk) == expected
    forget(desk)
    assert fill(desk) == expected


@pytest.mark.parametrize("trades", [True, False])
def test_an_import_that_replaces_another(desk: Desk, trades: bool) -> None:
    """The replaced one keeps what it said: no rows are left to work it out from. Also after a
    rebuild, which doesn't write the rows of holdings that a later report replaces."""
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, BY_NUMBER, other, trades=trades)
    desk.load(desk.first, BY_NUMBER, trades=trades)
    [old, new] = desk.session.scalars(select(Import.id).order_by(Import.id))
    one, two = desk.number().id, desk.number("2222222").id
    kept = {(old, name(BY_NUMBER), one), (old, name(other), two)}
    assert stored(desk) == kept | {(new, name(BY_NUMBER), one)}
    rebuild(desk.session, desk.settings)
    assert stored(desk) == kept | {(new, name(BY_NUMBER), one)}
    assert fill(desk) == kept | {(new, name(BY_NUMBER), one)}
    forget(desk)
    assert fill(desk) == {(new, name(BY_NUMBER), one)}


def test_a_deleted_portfolio_takes_only_its_own(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_NUMBER)
    kept = {
        m for m in stored(desk) if desk.session.get_one(Import, m[0]).portfolio_id == desk.second.id
    }
    assert len(kept) == 1
    desk.session.get_one(Portfolio, desk.first.id).hidden_since = datetime.now(UTC)
    desk.session.commit()
    delete_portfolio(desk.session, desk.settings, desk.first.id)
    assert stored(desk) == kept


def test_what_a_release_without_the_table_merged_is_worked_out(desk: Desk) -> None:
    """That release moves the rows and deletes the duplicate, and what is stored goes with it."""
    desk.load(desk.first, BY_ISIN, trades=True)
    desk.load(desk.second, BY_NUMBER)
    [first, second] = desk.session.scalars(select(Import.id).order_by(Import.id))
    number = desk.number().id
    other = desk.session.scalars(select(Security.id).where(Security.isin == ISIN)).one()
    for statement in (
        "UPDATE transactions SET security_id = :new WHERE security_id = :old",
        "DELETE FROM security_claims WHERE security_id = :old",
        "DELETE FROM securities WHERE id = :old",
        f"UPDATE securities SET isin = '{ISIN}' WHERE id = :new",
    ):
        params = {"new": number, "old": other}
        desk.session.execute(
            text(statement), {k: v for k, v in params.items() if f":{k}" in statement}
        )
    desk.session.commit()
    assert stored(desk) == {(second, name(BY_NUMBER), number)}
    assert [i.id for i in incomplete(desk.session, desk.first.id)] == [first]
    assert fill(desk) == {(first, name(BY_ISIN), number), (second, name(BY_NUMBER), number)}
    assert incomplete(desk.session, desk.first.id) == []


def test_where_the_rows_disagree_they_win(desk: Desk) -> None:
    desk.load(desk.first, USD, ILS)
    on = by_currency(desk)
    expected = stored(desk)
    for row in desk.session.scalars(select(ImportSecurity)):
        row.security_id = on["ILS"]
    desk.session.commit()
    assert fill(desk) == expected


def test_a_name_with_rows_on_several_securities(desk: Desk) -> None:
    """It gets the one with the most rows, the oldest of equals."""
    assumed = replace(USD, currency_stated=False)
    shekels = replace(assumed, currency="ILS")
    desk.load(desk.first, *[assumed] * 4, shekels, trades=True)
    [imp] = desk.session.scalars(select(Import.id))
    on = by_currency(desk)
    usd, ils = on["USD"], on["ILS"]
    rows = desk.session.scalars(
        select(Transaction).where(Transaction.security_id == usd).order_by(Transaction.id)
    ).all()
    for moved, security in ((1, usd), (2, min(usd, ils)), (3, ils)):
        rows[moved - 1].security_id = ils
        forget(desk)
        assert fill(desk) == {(imp, name(USD), security), (imp, name(shekels), ils)}


def test_a_file_that_reads_differently_now(desk: Desk) -> None:
    """What it was matched to stays under its old name, until a rebuild saves it under the new."""
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, USD, other, trades=True)
    [imp] = desk.session.scalars(select(Import.id))
    on, two = by_currency(desk)["USD"], desk.number("2222222").id
    assert stored(desk) == {(imp, name(USD), on), (imp, name(other), two)}
    renamed = replace(USD, kind=None)
    desk.said[0] = renamed
    desk.session.execute(delete(ImportSecurity).where(ImportSecurity.security_id == two))
    desk.session.commit()  # so the file is read again
    assert fill(desk) == {(imp, name(USD), on), (imp, name(other), two)}
    rebuild(desk.session, desk.settings)
    assert stored(desk) == {(imp, name(renamed), on), (imp, name(other), two)}


def test_a_file_that_is_gone_is_left_without(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.load(desk.first, BY_NUMBER)
    forget(desk)

    def gone(*_: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr("tik.ingest.staging.parse_file", gone)
    assert fill(desk) == set()
