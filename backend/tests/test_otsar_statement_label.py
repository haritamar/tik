"""A statement row labelled shekels whose amounts are in dollars (old#294): read as USD only when
the quantity, price, both values and the file's other USD rows agree; else it fails as before.
Without a price it is never reread: it fails when its two values differ (old#398)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from tik.config import Settings, get_settings
from tik.db.enums import PriceUnit
from tik.db.migrate import migrate
from tik.db.models import HoldingsSnapshot, Portfolio, Security
from tik.db.session import open_database
from tik.diagnostics.location import GridLocation
from tik.importers.base import ParseError, ParseResult, ReportFile
from tik.importers.otsar import OtsarStatement
from tik.ingest.staging import ImportService

from .synthetic import make_synthetic as ms

STOCK, BOND = ms.USD_STOCK[0], ms.USD_BOND[0]  # a per-unit and a per-100 dollar security
Patch = Callable[[D, D | None], tuple[D, D | None]]


def parse(
    *,
    mislabelled: frozenset[str] = frozenset(),
    holdings: list[tuple[str, str, str, D, D, str, D | None, D | None]] | None = None,
) -> ParseResult:
    data = ms.otsar_statement_xls(
        ms.OTSAR_STATEMENT if holdings is None else holdings, mislabelled=mislabelled
    )
    return OtsarStatement().parse(ReportFile("s.xls", data))


def alter(monkeypatch: pytest.MonkeyPatch, num: str, change: Patch) -> None:
    original = ms._statement_value

    def patched(n: str, qty: D, price: D, currency: str) -> tuple[D, D | None]:
        ils, ccy = original(n, qty, price, currency)
        return change(ils, ccy) if n == num else (ils, ccy)

    monkeypatch.setattr(ms, "_statement_value", patched)


def only_usd(num: str) -> list[tuple[str, str, str, D, D, str, D | None, D | None]]:
    return [h for h in ms.OTSAR_STATEMENT if h[5] != "USD" or h[1] == num]


def test_a_mislabelled_row_is_read_as_the_usd_row_it_is_per_unit() -> None:
    """The reference row (the bond) comes after the corrected one (the stock)."""
    result = parse(mislabelled=frozenset({STOCK}))
    good = parse()
    row = next(h for h in result.holdings if h.security.key == STOCK)
    expected = next(h for h in good.holdings if h.security.key == STOCK)
    assert row.security.currency == "USD" and row.security.price_unit is PriceUnit.MAJOR
    assert (row.price, row.value_ils, row.value_ccy) == (D("125.5"), D("3514"), D("1004"))
    assert row.cost_basis_ils is None and row.security.currency_stated
    assert "quoted_per_100" not in row.raw and row.raw["currency_label_corrected"] == "true"
    assert row.security == expected.security and row.price == expected.price
    (note,) = result.warnings
    assert note.code == "currency_label_corrected"
    assert note.params == {"security_key": STOCK, "security_name": ms.USD_STOCK[1]}
    assert ms.USD_STOCK[1] in note and "dollars" in note
    assert not good.warnings


def test_the_note_names_a_security_without_html_entities() -> None:
    rows = [(*h[:2], "SYNTH R&amp;D", *h[3:]) if h[1] == STOCK else h for h in ms.OTSAR_STATEMENT]
    (note,) = parse(mislabelled=frozenset({STOCK}), holdings=rows).warnings
    assert note.params["security_name"] == "SYNTH R&D"
    assert note.startswith("SYNTH R&D: ")


def test_a_mislabelled_per_100_row_is_stored_per_unit() -> None:
    result = parse(mislabelled=frozenset({BOND}))  # the reference (the stock) comes before it
    row = next(h for h in result.holdings if h.security.key == BOND)
    assert row.security.currency == "USD" and row.price == D("0.9825")
    assert row.raw["quoted_per_100"] == "true" and row.raw["currency_label_corrected"] == "true"
    assert [n.params["security_key"] for n in result.warnings] == [BOND]


def test_corrected_rows_each_get_a_note_and_are_never_a_reference() -> None:
    holdings = [
        *ms.OTSAR_STATEMENT,
        ("מניות", "5555555", "מניה נוספת", D(10), D(20), "USD", D(1), None),
    ]
    result = parse(mislabelled=frozenset({STOCK, BOND}), holdings=holdings)
    assert len(result.warnings) == 2
    with pytest.raises(ParseError, match="quantity \\* price / 100"):  # no reference left
        parse(mislabelled=frozenset({STOCK, BOND}))


def test_no_usd_row_to_compare_with_fails_as_before() -> None:
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value") as e:
        parse(mislabelled=frozenset({STOCK}), holdings=only_usd(STOCK))
    assert e.value.gap is not None and e.value.gap.currency == "ILS"
    assert e.value.gap.amount == D("10.04") - D("3514")


def test_a_rate_off_by_more_than_a_tenth_of_a_percent_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alter(monkeypatch, STOCK, lambda ils, ccy: (ils * D("1.002"), ccy))
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value"):
        parse(mislabelled=frozenset({STOCK}))


def test_a_rate_within_a_tenth_of_a_percent_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    alter(monkeypatch, STOCK, lambda ils, ccy: (ils * D("1.0005"), ccy))
    assert len(parse(mislabelled=frozenset({STOCK})).warnings) == 1


def test_two_references_that_disagree_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    holdings = [
        *ms.OTSAR_STATEMENT,
        ("מניות", "5555555", "מניה נוספת", D(10), D(20), "USD", D(1), None),
    ]
    alter(monkeypatch, "5555555", lambda ils, ccy: (ils * D("1.01"), ccy))
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value"):
        parse(mislabelled=frozenset({STOCK}), holdings=holdings)


def test_a_value_in_currency_that_quantity_times_price_does_not_give_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alter(monkeypatch, STOCK, lambda ils, ccy: (ils * 2, None if ccy is None else ccy * 2))
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value"):
        parse(mislabelled=frozenset({STOCK}))


@pytest.mark.parametrize("missing", [None, D(0)])
def test_a_zero_or_missing_value_in_currency_fails(
    monkeypatch: pytest.MonkeyPatch, missing: D | None
) -> None:
    alter(monkeypatch, STOCK, lambda ils, ccy: (ils, missing))
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value"):
        parse(mislabelled=frozenset({STOCK}))


def test_an_ordinary_shekel_mismatch_keeps_its_error_and_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alter(monkeypatch, ms.MMF[0], lambda ils, ccy: (ils + 100, ccy))  # a USD row is present
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value") as e:
        parse()
    assert e.value.gap is not None and e.value.gap.amount == D(-100)


def test_a_row_without_units_is_never_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    """0 x price is within the check's allowance of a tiny value in currency, at the right rate."""
    holdings = [
        (*h[:3], D(0), *h[4:]) if h[1] == STOCK else h for h in ms.OTSAR_STATEMENT
    ]  # fmt: skip
    alter(monkeypatch, STOCK, lambda ils, ccy: (D("0.5") * ms.USD_RATE, D("0.5")))
    with pytest.raises(ParseError, match="quantity \\* price / 100 != value"):
        parse(mislabelled=frozenset({STOCK}), holdings=holdings)


def without_price(name: str, **kwargs: frozenset[str]) -> ReportFile:
    """The statement with the price cell of the named security's row left empty."""
    file = ReportFile("s.xls", ms.otsar_statement_xls(**kwargs))
    sheet = file.sheets[0]
    at = next(i for i, row in enumerate(sheet.rows) if name in row)
    cells = list(sheet.rows[at])
    cells[ms.OTSAR_STATEMENT_HEADER.index("שער") + 1] = None
    sheet.rows[at] = cells
    return file


@pytest.mark.parametrize("security", [ms.USD_STOCK, ms.USD_BOND])
def test_a_mislabelled_row_without_a_price_fails_with_its_gap(security: tuple[str, str]) -> None:
    """Also at the rate of the file's other USD row: nothing confirms the quantity."""
    file = without_price(security[1], mislabelled=frozenset({security[0]}))
    with pytest.raises(ParseError, match="without a price, value in currency != value") as e:
        OtsarStatement().parse(file)
    row = next(h for h in parse().holdings if h.security.key == security[0])
    assert row.value_ccy is not None and row.value_ils is not None
    assert e.value.gap is not None and e.value.gap.currency == "ILS"
    assert e.value.gap.amount == row.value_ccy - row.value_ils
    assert e.value.location == GridLocation(row.file_row_index, "Activities")


@pytest.mark.parametrize(
    ("ccy", "fails"), [(D("0.4"), True), (D(0), True), (D("1.39"), False), (None, False)]
)
def test_a_shekel_row_without_a_price_compares_even_small_values(
    monkeypatch: pytest.MonkeyPatch, ccy: D | None, fails: bool
) -> None:
    alter(monkeypatch, ms.MMF[0], lambda _ils, _ccy: (D("1.4"), ccy))
    file = without_price(ms.MMF[1])
    if fails:
        with pytest.raises(ParseError, match="without a price"):
            OtsarStatement().parse(file)
        return
    row = next(h for h in OtsarStatement().parse(file).holdings if h.security.key == ms.MMF[0])
    assert (row.security.currency, row.price, row.value_ils) == ("ILS", None, D("1.4"))


def test_rows_without_a_price_and_with_a_right_label_are_read() -> None:
    result = OtsarStatement().parse(without_price(ms.MMF[1]))
    row = next(h for h in result.holdings if h.security.key == ms.MMF[0])
    assert (row.security.currency, row.price, row.value_ils) == ("ILS", None, D(3721))
    assert row.cost_basis_ils == D(3660) and not result.warnings
    result = OtsarStatement().parse(without_price(ms.USD_STOCK[1]))
    row = next(h for h in result.holdings if h.security.key == STOCK)
    assert (row.security.currency, row.price, row.value_ccy) == ("USD", None, D(1004))


def test_an_unreadable_value_in_a_usd_row_says_where_it_is() -> None:
    file = ReportFile("s.xls", ms.otsar_statement_xls())
    sheet = file.sheets[0]
    at = next(i for i, row in enumerate(sheet.rows) if ms.USD_STOCK[1] in row)
    column = ms.OTSAR_STATEMENT_HEADER.index("שווי אחזקה במטבע") + 1
    cells = list(sheet.rows[at])
    cells[column] = "abc"
    sheet.rows[at] = cells
    with pytest.raises(ParseError, match="not a number") as e:
        OtsarStatement().parse(file)
    good = parse().holdings
    row = next(h.file_row_index for h in good if h.security.key == STOCK)
    assert e.value.location == GridLocation(row, "Activities")


@pytest.mark.parametrize("stored", [False, True])
def test_the_preview_names_the_security_and_the_commit_stores_it_in_dollars(stored: bool) -> None:
    """A security tik already has comes with its id (the UI links to it); a new one by name."""
    settings: Settings = get_settings()
    migrate(settings)
    db = open_database(settings)
    with db.sessions() as session:
        portfolio = Portfolio(name="Portfolio")
        session.add(portfolio)
        session.flush()
        svc = ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))
        expected: dict[str, object] = {"security_name": ms.USD_STOCK[1]}
        if stored:
            first = svc.stage(ReportFile("first.xls", ms.otsar_statement_xls()))
            svc.create_account(first.id, "Otsar", None)
            svc.commit(first.id)
            security = session.scalars(select(Security).where(Security.tase_number == STOCK)).one()
            expected["security_id"] = security.id
        data = ms.otsar_statement_xls(mislabelled=frozenset({STOCK}))
        imp = svc.stage(ReportFile("s.xls", data))
        if not stored:
            svc.create_account(imp.id, "Otsar", None)
        (note,) = [w for w in svc.preview(imp.id).warnings if w.code == "currency_label_corrected"]
        assert note.params == expected
        svc.commit(imp.id)
        security = session.scalars(select(Security).where(Security.tase_number == STOCK)).one()
        assert (security.currency, security.price_unit) == ("USD", PriceUnit.MAJOR)
        snapshot = session.scalars(
            select(HoldingsSnapshot).where(HoldingsSnapshot.security_id == security.id)
        ).one()
        assert (snapshot.price, snapshot.price_unit) == (D("125.5"), PriceUnit.MAJOR)
        assert (snapshot.value_ils, snapshot.value_ccy) == (D("3514"), D("1004"))
        assert snapshot.cost_basis_ils is None
    db.close()
