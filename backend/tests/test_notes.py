"""Messages the UI translates: a code and parameters, with the English text kept for the CLI."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.enums import CurrencySource, PriceUnit, SecurityKind, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Portfolio, Security
from tik.db.session import open_database
from tik.importers.base import ReportFile, SecurityRef
from tik.ingest.staging import ImportService
from tik.notes import Note
from tik.reconcile.health import account_health

from .synthetic import make_synthetic as ms
from .test_health import load

REMAP = [("מכירה", None, TransactionType.SELL)]


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


def test_a_note_is_its_english_text_with_a_code_and_plain_parameters() -> None:
    note = Note("x", "the text", day=date(2025, 1, 2), amount=D("1.50"), count=3, name=None)
    assert note == "the text" and note.code == "x"
    assert note.params == {"day": "2025-01-02", "amount": "1.50", "count": 3}  # None is left out
    assert json.dumps(note.params)
    more = note.with_params(security_id=7)
    assert (more, more.code, more.params["security_id"]) == ("the text", "x", 7)
    with pytest.raises(TypeError):
        Note("x", "y", flag=True)


def foreign_holdings(svc: ImportService) -> tuple[Account, int]:
    """An Excellence account with its holdings staged (not committed): returns the staged id."""
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=REMAP)
    imp = svc.stage(ReportFile("eod.xlsx", ms.excellence_end_of_day_xlsx()))
    svc.update(imp.id, account_id=account.id)
    return account, imp.id


def currency_notes(svc: ImportService, imp_id: int) -> list[Note]:
    return [w for w in svc.preview(imp_id).warnings if w.code == "foreign_currency_unknown"]


def test_excellence_warns_about_a_foreign_currency_only_while_it_is_unknown(
    svc: ImportService,
) -> None:
    _, imp_id = foreign_holdings(svc)
    (note,) = currency_notes(svc, imp_id)  # nothing stored says the fund's currency
    assert note.params["security_name"] and "security_key" not in note.params
    assert "security_id" not in note.params  # not stored yet
    svc.commit(imp_id)
    fund = svc.session.scalar(select(Security).where(Security.currency.is_(None)))
    assert fund is not None
    lines = [
        (*line[:2], D(10000), *line[3:5], D(10000)) if line[1] == "-" else line
        for line in ms.EXC_EOD_LINES
    ]  # another copy of the holdings, with other cash
    again = svc.stage(ReportFile("eod2.xlsx", ms.excellence_end_of_day_xlsx(lines)))
    (note,) = currency_notes(svc, again.id)
    assert note.params["security_id"] == fund.id  # stored now: the UI links its name
    assert note.params["security_name"] == fund.name
    # Once the currency is known (set by the portfolio, or filled by a transactions import) the
    # parser's warning has nothing left to say.
    fund.currency = "USD"
    svc.session.flush()
    assert currency_notes(svc, again.id) == []


def test_a_security_without_a_currency_is_a_note_on_its_account(
    svc: ImportService, session: Session
) -> None:
    account, imp_id = foreign_holdings(svc)
    svc.commit(imp_id)
    (note,) = [m for m in account_health(session, account).messages if m.code == "currency_unknown"]
    fund = session.scalar(select(Security).where(Security.currency.is_(None)))
    assert fund is not None
    assert note.level == "warning"
    assert note.params == {"security_id": fund.id, "security_name": fund.name}
    fund.currency = "USD"  # answered, or filled by a transactions import
    session.flush()
    codes = [m.code for m in account_health(session, account).messages]
    assert "currency_unknown" not in codes


def test_every_health_message_has_a_code_and_parameters_that_travel(
    svc: ImportService, session: Session
) -> None:
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=REMAP)
    messages = account_health(session, account).messages
    assert messages  # no holdings report
    for m in messages:
        assert m.code and m.text
        json.dumps(m.params)


def used_codes() -> set[str]:
    """Every code the backend gives a note: `Note("code"`, `warn("code"`, `fail("code"` and the
    codes a conditional picks between."""
    src = Path(__file__).resolve().parents[1] / "src" / "tik"
    found: set[str] = set()
    for path in src.rglob("*.py"):
        text = path.read_text()
        found |= set(re.findall(r'(?:Note|warn|fail)\(\s*"([a-z_0-9]+)"', text))
        pick = r'(?:Note|warn|fail)\(\s*"([a-z_0-9]+)"\s+if\s+[^,]+?\s+else\s+"([a-z_0-9]+)"'
        for first, second in re.findall(pick, text):
            found |= {first, second}
        errors = r'(?:AnalyticsError|MarketError)\(\s*(?:f?"[^"]*"\s*)+,\s*"([a-z_0-9]+)"'
        found |= set(re.findall(errors, text))
    return found - {"note", "problem"}


@pytest.mark.parametrize("language", ["en", "he"])
def test_every_code_has_wording_in_both_languages(language: str) -> None:
    locale = Path(__file__).resolve().parents[2] / "frontend" / "src" / "i18n" / f"{language}.json"
    notes = json.loads(locale.read_text())["notes"]
    keys = set(notes)
    plural = {re.sub(r"_(one|two|other)$", "", k) for k in keys}
    # A code with a direction is worded once per direction.
    base = {re.sub(r"_(in|out|more|less|above|below)$", "", k) for k in plural}
    missing = sorted(c for c in used_codes() if c not in plural and c not in base)
    assert not missing, f"no {language} wording for {missing}"
    assert {"foreign_currency_unknown", "currency_unknown", "holdings_differ"} <= used_codes()


def _fund(svc: ImportService, currency: str | None, source: CurrencySource | None) -> Security:
    fund = Security(tase_number="7777777", name="Global Fund", currency=currency,
                    currency_source=source, price_unit=PriceUnit.MAJOR,
                    kind=SecurityKind.ETF)  # fmt: skip
    svc.session.add(fund)
    svc.session.flush()
    return fund


def _ref(currency: str | None, stated: bool = True) -> SecurityRef:
    return SecurityRef(
        key="7777777", currency=currency, currency_stated=stated, price_unit=PriceUnit.MAJOR
    )


def _checked(svc: ImportService, currency: str | None, stated: bool = True) -> SimpleNamespace:
    """What the preview says about a report that states `currency` for the fund."""
    preview = SimpleNamespace(warnings=[], conflicts=[])
    result = SimpleNamespace(
        transactions=[], holdings=[SimpleNamespace(security=_ref(currency, stated))]
    )
    svc._security_notes(preview, result)  # type: ignore[arg-type]
    return preview


def test_a_report_confirms_or_replaces_the_portfolios_currency_pick(svc: ImportService) -> None:
    fund = _fund(svc, "USD", CurrencySource.MANUAL)
    assert _checked(svc, "USD").warnings == []  # the same currency: nothing to say
    svc._security_id(_ref("USD"))
    assert (fund.currency, fund.currency_source) == ("USD", CurrencySource.REPORT)
    # A report that says another currency than the pick replaces it, and the preview says so.
    fund.currency, fund.currency_source = "USD", CurrencySource.MANUAL
    preview = _checked(svc, "EUR")
    (note,) = preview.warnings
    assert note.code == "currency_replaced" and preview.conflicts == []
    assert note.params == {"security_id": fund.id, "security_name": "Global Fund",
                           "stored": "USD", "reported": "EUR"}  # fmt: skip
    svc._security_id(_ref("EUR"))
    assert (fund.currency, fund.currency_source) == ("EUR", CurrencySource.REPORT)


def test_a_report_never_silently_changes_the_currency_another_report_stated(
    svc: ImportService, monkeypatch: pytest.MonkeyPatch
) -> None:
    fund = _fund(svc, "USD", CurrencySource.REPORT)
    monkeypatch.setattr(svc, "_currency_backed", lambda security: True)  # its rows are there
    preview = _checked(svc, "EUR")
    (note,) = preview.conflicts
    assert note.code == "currency_conflict" and preview.warnings == []
    assert note.params["stored"] == "USD" and note.params["reported"] == "EUR"
    assert _checked(svc, "USD").conflicts == []
    svc._security_id(_ref("EUR"))  # the preview blocks the commit; staging itself keeps it too
    assert (fund.currency, fund.currency_source) == ("USD", CurrencySource.REPORT)
    # A report that doesn't state a currency says nothing, and sets nothing.
    assert _checked(svc, None).conflicts == []


def test_a_report_gives_an_unknown_currency_and_its_source(svc: ImportService) -> None:
    fund = _fund(svc, None, None)
    svc._security_id(_ref("GBP"))
    assert (fund.currency, fund.currency_source) == ("GBP", CurrencySource.REPORT)
    new = svc._security_id(
        SecurityRef(key="8888888", currency="EUR", currency_stated=True, price_unit=PriceUnit.MAJOR)
    )
    created = svc.session.get(Security, new)
    assert created is not None and created.currency_source is CurrencySource.REPORT


def test_problems_carry_codes_the_ui_words() -> None:
    from tik.analytics.flows import AnalyticsError
    from tik.analytics.market import MarketError
    from tik.notes import note_of

    e = MarketError("Fund Z: no price", "no_price", security_id=3, security_name="Fund Z")
    assert note_of(e).code == "no_price"
    named = note_of(e, "Broker")
    assert named == "Broker: Fund Z: no price" and named.params["account"] == "Broker"
    assert note_of(AnalyticsError("plain")).code == "problem"
    assert note_of(RuntimeError("boom")).code == "problem"


def test_a_currency_the_report_does_not_state_as_the_quote_currency_changes_nothing(
    svc: ImportService,
) -> None:
    # A manual-history row paid in shekels says the cash currency, not the security's.
    portfolios_pick = _fund(svc, "USD", CurrencySource.MANUAL)
    assert _checked(svc, "ILS", stated=False).warnings == []
    svc._security_id(_ref("ILS", stated=False))
    assert (portfolios_pick.currency, portfolios_pick.currency_source) == (
        "USD",
        CurrencySource.MANUAL,
    )
    # Nor does it conflict with what a report stated (BTC from Kraken, then a history in ILS).
    portfolios_pick.currency_source = CurrencySource.REPORT
    assert _checked(svc, "ILS", stated=False).conflicts == []
    svc._security_id(_ref("ILS", stated=False))
    assert (portfolios_pick.currency, portfolios_pick.currency_source) == (
        "USD",
        CurrencySource.REPORT,
    )
    # It still fills a currency that is unknown, without claiming a report stated it.
    unknown = Security(tase_number="7777778", name="Other Fund", currency=None,
                       price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    svc.session.add(unknown)
    svc.session.flush()
    svc._security_id(SecurityRef(key="7777778", currency="ILS", price_unit=PriceUnit.MAJOR))
    assert (unknown.currency, unknown.currency_source) == ("ILS", None)
    # ...and a currency a report does state then replaces it, quietly.
    ref = SecurityRef(key="7777778", currency="EUR", currency_stated=True,
                      price_unit=PriceUnit.MAJOR)  # fmt: skip
    assert _checked_ref(svc, ref).warnings == []
    svc._security_id(ref)
    assert (unknown.currency, unknown.currency_source) == ("EUR", CurrencySource.REPORT)


def _checked_ref(svc: ImportService, ref: SecurityRef) -> SimpleNamespace:
    preview = SimpleNamespace(warnings=[], conflicts=[])
    result = SimpleNamespace(transactions=[], holdings=[SimpleNamespace(security=ref)])
    svc._security_notes(preview, result)  # type: ignore[arg-type]
    return preview


def test_a_crypto_assets_currency_is_never_replaced_or_in_conflict(svc: ImportService) -> None:
    btc = Security(symbol="BTC", name="BTC", currency="USD", currency_source=CurrencySource.REPORT,
                   price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
    svc.session.add(btc)
    svc.session.flush()
    ref = SecurityRef(key="BTC", symbol="BTC", currency="ILS", currency_stated=True,
                      price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
    assert _checked_ref(svc, ref).conflicts == []
    svc._security_id(ref)
    assert btc.currency == "USD"


def test_only_parsers_that_read_the_quote_currency_say_it_is_stated() -> None:
    """Manual history (the trade's cash currency) and Kraken (USD for every coin) don't."""
    from tik.importers import kraken, manual

    assert kraken._crypto("BTC").currency_stated is False
    assert not SecurityRef(key="1", currency="ILS", price_unit=PriceUnit.AGOROT).currency_stated
    src = Path(manual.__file__).read_text()
    assert "currency_stated" not in src
    root = Path(manual.__file__).parent
    for name in ("ibkr", "otsar", "spark", "excellence"):
        assert "currency_stated" in (root / f"{name}.py").read_text(), name


def test_a_merge_carries_the_currency_with_its_source(svc: ImportService) -> None:
    from tik.ingest.merge_securities import merge_security

    survivor = Security(isin="US0000000001", name="A", currency=None, price_unit=PriceUnit.MAJOR,
                        kind=SecurityKind.ETF)  # fmt: skip
    duplicate = Security(tase_number="7000001", name="A", currency="EUR",
                         currency_source=CurrencySource.MANUAL, price_unit=PriceUnit.MAJOR,
                         kind=SecurityKind.ETF)  # fmt: skip
    svc.session.add_all([survivor, duplicate])
    svc.session.flush()
    merge_security(svc.session, duplicate, survivor)
    assert (survivor.currency, survivor.currency_source) == ("EUR", CurrencySource.MANUAL)


def test_only_a_priced_trade_states_a_securitys_currency(
    svc: ImportService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shekel tax or fee row on a dollar security says what it was paid in, not what the
    security is traded in: it neither replaces nor conflicts."""
    from tik.db.enums import Institution, ReportKind
    from tik.importers.base import ParsedTransaction, ParseResult
    from tik.ingest import staging

    imp = svc.stage(ReportFile("e.xlsx", ms.excellence_transactions_xlsx()))

    def row(index: int, type_: TransactionType, price: D | None) -> ParsedTransaction:
        usd = SecurityRef(key="7777777", currency="ILS", currency_stated=True,
                          price_unit=PriceUnit.MAJOR)  # fmt: skip
        return ParsedTransaction(file_row_index=index, value_date=date(2025, 1, 1),
                                 raw_action="x", security=usd, price=price, currency="ILS",
                                 amount_ccy=D(1), type=type_, raw={})  # fmt: skip

    parsed = ParseResult(Institution.EXCELLENCE, ReportKind.TRANSACTIONS, "t")
    parsed.transactions = [
        row(1, TransactionType.BUY, D(5)),
        row(2, TransactionType.FEE_OTHER, None),
        row(3, TransactionType.TAX, D(5)),
        row(4, TransactionType.DIVIDEND, None),
        row(5, TransactionType.SELL, None),
    ]
    monkeypatch.setattr(staging, "parse_file", lambda *_a, **_k: parsed)
    stated = [
        t.security.currency_stated for t in svc._parse(imp).transactions if t.security is not None
    ]
    assert stated == [True, False, False, False, False]
    # Against a stored USD a report stated, only the trade row would conflict.
    _fund(svc, "USD", CurrencySource.REPORT)
    preview = SimpleNamespace(warnings=[], conflicts=[])
    svc._security_notes(preview, SimpleNamespace(  # type: ignore[arg-type]
        transactions=[t for t in parsed.transactions if t.type is not TransactionType.BUY],
        holdings=[]))  # fmt: skip
    assert preview.conflicts == [] and preview.warnings == []
