"""The shared facts of a security that a person may suggest and an admin enters (#308): what each
is, how it is checked, what tik uses today, entering it by hand and taking that back.

Every value is an amount, a day, a code or a choice from a list, never free text, as an admin reads
what somebody else sent. The checks are those of the admin's own forms
(`api/routes/securities.py`). Figures are read for no portfolio, so nothing here depends on whose
question it is (docs/plan/21, "Suggestions for shared security data")."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.classification import Classifier, ManagerKind, manager_key
from tik.analytics.fund_metadata import FUND_KINDS, Figure, FundFacts
from tik.db.enums import (
    AssetClass,
    CurrencySource,
    KindSource,
    PriceSource,
    PriceUnit,
    Region,
    SecurityKind,
    SplitSource,
    Style,
    SuggestionField,
)
from tik.db.models import FundMetadata, Price, Security, SecurityClassification, SecuritySplit
from tik.importers.manual import CURRENCIES
from tik.marketdata import fund_catalog
from tik.marketdata.edit import (
    PriceDateError,
    SplitRefused,
    check_manual_price,
    check_manual_split,
    far_from,
    replace_ticker,
    set_manual_price,
    set_manual_split,
    set_ticker,
    ticker_origin,
)
from tik.marketdata.funder import FUNDER
from tik.marketdata.prices import PRIORITY, PriceError, yahoo_ticker
from tik.marketdata.tase import tase_number
from tik.reconcile.freshness import local_today
from tik.reconcile.fund_questions import asks_ticker
from tik.reconcile.kind_questions import enter_kind

FEE_MAX = Decimal(10)
EXPOSURE_LIMIT = Decimal(300)
MAX_PLACES = 6
MOST = Decimal(10) ** 18  # what a column holds

GUARANTEED = "guaranteed_bonds"  # bonds, marked guaranteed: one choice in the list of classes

F = SuggestionField
ON_A_DAY = frozenset({F.PRICE, F.SPLIT})
# The other answers to "What is NAME's ticker?" (#492): suggested only while it is asked.
TICKER_ANSWERS = frozenset({F.KIND, F.NO_TICKER})
# Not taken yet: the previous release can't load a suggestion of a field that it doesn't know, so
# one release only reads them, and the next one takes them.
NOT_YET = TICKER_ANSWERS
# The manual entry's column; the fee is the whole yearly fee, in `ter_pct`.
FUND_COLUMNS = {
    F.FEE: "ter_pct",
    F.EQUITY: "equity_exposure_pct",
    F.FX: "fx_exposure_pct",
    F.BONDS: "bond_exposure_pct",
}
# What the row says of its fee: gone with the fee that they described.
SOURCE_OF_FEE = ("source", "source_url", "as_of")
OF_THE_FEE = ("mgmt_fee_pct", *SOURCE_OF_FEE)
CHOICES: dict[SuggestionField, tuple[str, ...]] = {
    F.ASSET_CLASS: (
        *(c.value for c in AssetClass if c is not AssetClass.UNCLASSIFIED),
        GUARANTEED,
    ),
    F.REGION: tuple(r.value for r in Region if r is not Region.UNCLASSIFIED),
    F.STYLE: tuple(s.value for s in Style if s is not Style.UNCLASSIFIED),
    F.KIND: (SecurityKind.BOND.value,),
    F.NO_TICKER: ("yes",),
}


class FactError(ValueError):
    """The value can't be taken; `code` is the one the admin's form answers with."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Fact:
    value: str  # a code, or a plain decimal
    day: date | None = None  # a price's, a split's
    unit: PriceUnit | None = None  # a price's
    currency: str | None = None  # a price's

    def text(self) -> str:
        """As stored: one text for one value, so the same suggestion is one row."""
        parts = [self.day and self.day.isoformat(), self.value, self.unit, self.currency]
        return " ".join(str(p) for p in parts if p is not None)

    def json(self) -> dict[str, str | None]:
        return {
            "value": self.value,
            "day": self.day.isoformat() if self.day else None,
            "unit": self.unit.value if self.unit else None,
            "currency": self.currency,
        }


def read(field: SuggestionField, text: str) -> Fact:
    """A stored value (`Fact.text`)."""
    if field not in ON_A_DAY:
        return Fact(text)
    day, value, *more = text.split(" ")
    unit, currency = (PriceUnit(more[0]), more[1]) if more else (None, None)
    return Fact(value, date.fromisoformat(day), unit, currency)


def plain(number: Decimal) -> str:
    """A decimal one way only: no exponent and no zeros at the end."""
    text = format(number or Decimal(0), "f")  # (never "-0")
    return text.rstrip("0").rstrip(".") if "." in text else text


def percent(text: str | None, code: str, low: Decimal, high: Decimal) -> Decimal | None:
    """A typed percent as an exact Decimal in [low, high]; None for a blank (no figure)."""
    if text is None or not text.strip():
        return None
    value = _number(text, code)
    if value.as_tuple().exponent < -MAX_PLACES:  # type: ignore[operator]
        raise FactError(code, f"not a plain number with at most {MAX_PLACES} decimals")
    if not low <= value <= high:
        raise FactError(code, f"out of range ({low} to {high})")
    return value


def _number(text: str, code: str) -> Decimal:
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise FactError(code, f"not a number: {text!r}") from None
    if not value.is_finite() or abs(value) >= MOST:
        raise FactError(code, f"not a number: {text!r}")
    return value


def currency_code(text: str) -> str:
    """A currency as typed, as the code tik stores."""
    code = text.strip().upper()
    if code not in CURRENCIES:
        raise FactError("bad_currency", f"not a currency tik handles: {text!r}")
    return code


def _refusal(e: PriceError, code: str) -> FactError:
    if isinstance(e, PriceDateError):
        return FactError("future_date" if e.future else "bad_date", str(e))
    return FactError(e.code if isinstance(e, SplitRefused) else code, str(e))


def fields_of(security: Security) -> list[SuggestionField]:
    """What may be suggested for the security as it is now, but for `TICKER_ANSWERS`."""
    if security.kind is SecurityKind.CASH:
        return []
    found = [F.TICKER]
    coin = security.price_unit is PriceUnit.CRYPTO or security.kind is SecurityKind.CRYPTO
    if security.currency_source is not CurrencySource.REPORT and not coin:
        found.append(F.CURRENCY)
    if security.currency is not None:
        found.append(F.PRICE)
    if not coin:
        found.append(F.SPLIT)
    if security.kind in FUND_KINDS:
        found += FUND_COLUMNS
    return [*found, F.ASSET_CLASS, F.REGION, F.STYLE, F.MANAGER]


def check(
    session: Session,
    security: Security,
    field: SuggestionField,
    value: str,
    day: date | None = None,
    unit: PriceUnit | None = None,
) -> Fact:
    """The value as typed, once the admin's form would take it."""
    if field in NOT_YET:
        raise FactError("not_yet", "tik doesn't take this suggestion yet")
    if field in TICKER_ANSWERS:
        if not asks_ticker(session, security):
            raise FactError("ticker_not_asked", "tik doesn't ask for this security's ticker")
    elif field not in fields_of(security):
        if field is F.CURRENCY:
            raise FactError("currency_known", "a report states the security's currency")
        if field is F.PRICE:
            raise FactError("no_currency", "the security has no currency yet")
        if field is F.SPLIT:
            raise FactError("split_not_supported", "a coin or a currency has no stock splits")
        raise FactError("not_a_fund", "only an ETF or a fund has fund details")
    if field in ON_A_DAY and day is None:
        raise FactError("bad_date", "give the day")
    if field in CHOICES:
        code = value.strip()
        if code not in CHOICES[field]:
            raise FactError(
                {
                    F.ASSET_CLASS: "bad_class",
                    F.REGION: "bad_region",
                    F.KIND: "bad_kind",
                    F.NO_TICKER: "bad_ticker",
                }.get(field, "bad_style"),
                f"not one of: {', '.join(CHOICES[field])}",
            )
        return Fact(code)
    if field is F.MANAGER:
        names = {manager_key(m).key: m for m in fund_catalog.managers()}
        name = names.get(manager_key(value).key)
        if name is None:
            raise FactError("unknown_manager", "not a fund manager that tik's lists name")
        return Fact(name)
    if field is F.CURRENCY:
        return Fact(currency_code(value))
    if field is F.TICKER:
        try:
            ticker = yahoo_ticker(value)
        except PriceError as e:
            raise FactError("bad_ticker", str(e)) from None
        if ticker == FUNDER and tase_number(security) is None:
            raise FactError("bad_ticker", "Funder prices need a TASE security number")
        return Fact(ticker)
    if field in FUND_COLUMNS:
        fee = field is F.FEE
        low, high = (Decimal(0), FEE_MAX) if fee else (-EXPOSURE_LIMIT, EXPOSURE_LIMIT)
        number = percent(value, "bad_fee" if fee else "bad_exposure", low, high)
        if number is None:
            raise FactError("empty_entry", "give the figure")
        return Fact(plain(number))
    assert day is not None
    code = "bad_price" if field is F.PRICE else "bad_split"
    number = _number(value, code)
    try:
        if field is F.SPLIT:
            check_manual_split(session, security, day, number)
            return Fact(plain(number), day)
        currency = check_manual_price(security, day, number)
    except PriceError as e:
        raise _refusal(e, code) from None
    coin = security.price_unit is PriceUnit.CRYPTO
    if unit is None or coin != (unit is PriceUnit.CRYPTO):  # a coin has one unit, its own
        unit = security.price_unit
    return Fact(plain(number), day, unit, currency)


class Today:
    """What tik uses now. One for each request: what is read once isn't read again."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.day = local_today()
        self._facts = FundFacts(session)
        self._classifier = Classifier(session, self._facts)

    def _figure(self, security: Security, field: SuggestionField) -> Figure | None:
        of = {F.FEE: self._facts.fee, F.EQUITY: self._facts.equity, F.FX: self._facts.fx,
              F.BONDS: self._facts.bonds}  # fmt: skip
        return of[field](security.id, self.day)

    def fact(self, security: Security, field: SuggestionField, day: date | None) -> Fact | None:
        """What tik has in the place of a suggested value (None: nothing)."""
        if field is F.TICKER:
            ticker, _ = ticker_origin(self.session, security)
            return None if ticker is None else Fact(ticker)
        if field is F.KIND:
            return Fact(security.kind.value)
        if field is F.NO_TICKER:
            return Fact("yes") if security.no_ticker else None
        if field is F.CURRENCY:
            return None if security.currency is None else Fact(security.currency)
        if field is F.PRICE:
            prices = self.session.scalars(
                select(Price).where(Price.security_id == security.id, Price.date == day)
            )
            price = min(prices, key=lambda p: PRIORITY[p.source], default=None)
            if price is None:
                return None
            return Fact(plain(price.close), price.date, price.unit, price.currency)
        if field is F.SPLIT:
            split = self.session.get(SecuritySplit, (security.id, day))
            return None if split is None else Fact(plain(split.ratio), split.date)
        if field in FUND_COLUMNS:
            figure = self._figure(security, field)
            return None if figure is None else Fact(plain(figure.pct))
        found = self._classifier.effective(security.id, self.day)
        if field is F.MANAGER:
            named = found.manager.kind is ManagerKind.MANAGER and found.manager.name
            return Fact(named) if named else None
        if field is F.ASSET_CLASS:
            if len(found.classes) > 1:
                return Fact("mixed")
            guaranteed = found.guaranteed and found.asset_class is AssetClass.BONDS
            code = GUARANTEED if guaranteed else found.asset_class.value
        else:
            code = (found.region if field is F.REGION else found.style).value
        return None if code == "unclassified" else Fact(code)

    def changes(self, security: Security, field: SuggestionField, fact: Fact) -> bool:
        """Whether entering the value by hand is still possible and would change something."""
        if field in TICKER_ANSWERS:  # each of them ends the question
            return asks_ticker(self.session, security)
        if field not in fields_of(security):
            return False
        if field is F.PRICE and fact.currency != security.currency:
            return False  # it was a price in another currency
        if fact.value == FUNDER and field is F.TICKER and tase_number(security) is None:
            return False
        if field is F.SPLIT:
            assert fact.day is not None
            try:
                check_manual_split(self.session, security, fact.day, Decimal(fact.value))
            except PriceError:
                return False
        if field in FUND_COLUMNS:  # the same figure as an estimate is known for certain now
            figure = self._figure(security, field)
            return figure is None or figure.estimated or figure.pct != Decimal(fact.value)
        now = self.fact(security, field, fact.day)
        if field is F.MANAGER and now is not None:
            return manager_key(now.value).key != manager_key(fact.value).key
        return now != fact

    def far(self, security: Security, field: SuggestionField, fact: Fact) -> Price | None:
        """The nearest stored price, where a suggested one is so far off that its unit may be
        wrong."""
        if field is not F.PRICE:
            return None
        assert fact.day is not None and fact.unit is not None
        return far_from(self.session, security, fact.day, Decimal(fact.value), fact.unit)


def entered(session: Session, security: Security, field: SuggestionField, fact: Fact) -> bool:
    """Whether the value is the one entered by hand now."""
    if field is F.TICKER:
        return security.ticker == fact.value
    if field is F.KIND:
        return (security.kind.value, security.kind_source) == (fact.value, KindSource.MANUAL)
    if field is F.NO_TICKER:
        return security.no_ticker
    if field is F.CURRENCY:
        return (security.currency, security.currency_source) == (fact.value, CurrencySource.MANUAL)
    if field is F.PRICE:
        price = session.get(Price, (security.id, fact.day, PriceSource.MANUAL))
        return price is not None and (price.close, price.unit, price.currency) == (
            Decimal(fact.value), fact.unit, fact.currency)  # fmt: skip
    if field is F.SPLIT:
        split = session.get(SecuritySplit, (security.id, fact.day))
        return (
            split is not None
            and split.source is SplitSource.MANUAL
            and split.ratio == Decimal(fact.value)
        )
    if field in FUND_COLUMNS:
        row = _fund_row(session, security)
        return row is not None and getattr(row, FUND_COLUMNS[field]) == Decimal(fact.value)
    tag = session.get(SecurityClassification, security.id)
    if tag is None:
        return False
    if field is F.ASSET_CLASS:
        return (tag.asset_class, tag.guaranteed) == _class(fact.value)
    return bool(getattr(tag, field.value) == fact.value)


def _class(code: str) -> tuple[AssetClass, bool]:
    return (AssetClass.BONDS, True) if code == GUARANTEED else (AssetClass(code), False)


def _fund_row(session: Session, security: Security) -> FundMetadata | None:
    row = session.get(FundMetadata, security.id)
    return row if row is not None and row.is_manual else None


def enter(
    session: Session, security: Security, field: SuggestionField, fact: Fact
) -> dict[str, Any]:
    """Enter the value by hand, for everyone who holds the security. What it returns is what
    `take_back` puts back. The caller saw that it `changes` something. Doesn't commit."""
    undo: dict[str, Any] = {}
    if field is F.TICKER:
        undo = {"ticker": security.ticker, "no_ticker": security.no_ticker}
        set_ticker(session, security, fact.value)
    elif field is F.KIND:
        kind_source = security.kind_source
        undo = {"kind": security.kind.value, "source": kind_source and kind_source.value}
        enter_kind(session, security, SecurityKind(fact.value))
    elif field is F.NO_TICKER:
        security.no_ticker = True
    elif field is F.CURRENCY:
        source = security.currency_source
        undo = {"currency": security.currency, "source": source and source.value}
        security.currency, security.currency_source = fact.value, CurrencySource.MANUAL
    elif field is F.PRICE:
        assert fact.day is not None
        before = session.get(Price, (security.id, fact.day, PriceSource.MANUAL))
        if before is not None:
            undo = {"close": plain(before.close), "unit": before.unit.value,
                    "currency": before.currency}  # fmt: skip
        set_manual_price(session, security, fact.day, Decimal(fact.value), fact.unit, confirm=True)
    elif field is F.SPLIT:
        assert fact.day is not None
        split = session.get(SecuritySplit, (security.id, fact.day))
        undo = {"ratio": None if split is None else plain(split.ratio)}
        set_manual_split(session, security, fact.day, Decimal(fact.value))
    elif field in FUND_COLUMNS:
        undo = _enter_figure(session, security, field, Decimal(fact.value))
    else:
        undo = _enter_tag(session, security, field, fact.value)
    session.flush()
    return undo


def _enter_figure(
    session: Session, security: Security, field: SuggestionField, value: Decimal
) -> dict[str, Any]:
    row = session.get(FundMetadata, security.id)
    if row is None or not row.is_manual:  # (another kind of row is never read)
        if row is not None:
            session.delete(row)
            session.flush()
        row = FundMetadata(security_id=security.id, is_manual=True)
        session.add(row)
        session.flush()
    columns = [FUND_COLUMNS[field], *(OF_THE_FEE if field is F.FEE else ())]
    undo: dict[str, Any] = {}
    for column in columns:
        old = getattr(row, column)
        undo[column] = None if old is None else str(old)
        setattr(row, column, None)
    setattr(row, columns[0], value)
    return undo


def _enter_tag(
    session: Session, security: Security, field: SuggestionField, value: str
) -> dict[str, Any]:
    tag = session.get(SecurityClassification, security.id)
    if tag is None:
        tag = SecurityClassification(security_id=security.id, guaranteed=False)
        session.add(tag)
    tag.updated_at = datetime.now(UTC)
    undo: dict[str, Any] = {field.value: getattr(tag, field.value)}
    if field is F.ASSET_CLASS:
        undo["guaranteed"] = tag.guaranteed
        tag.asset_class, tag.guaranteed = _class(value)
    elif field is F.REGION:
        tag.region = Region(value)
    elif field is F.STYLE:
        tag.style = Style(value)
    else:
        tag.manager = value
    return undo


def take_back(
    session: Session, security: Security, field: SuggestionField, fact: Fact, undo: dict[str, Any]
) -> None:
    """Put back what `enter` replaced. The caller saw that the value is still `entered`."""
    if field is F.TICKER:
        replace_ticker(session, security, lambda: setattr(security, "ticker", undo["ticker"]))
        security.no_ticker = undo["no_ticker"]
    elif field is F.KIND:
        source = undo["source"]
        security.kind, security.kind_source = (
            SecurityKind(undo["kind"]),
            source and KindSource(source),
        )
    elif field is F.NO_TICKER:
        security.no_ticker = False
    elif field is F.CURRENCY:
        source = undo["source"]
        security.currency = undo["currency"]
        security.currency_source = source and CurrencySource(source)
    elif field is F.PRICE:
        price = session.get_one(Price, (security.id, fact.day, PriceSource.MANUAL))
        if undo:
            price.close, price.unit = Decimal(undo["close"]), PriceUnit(undo["unit"])
            price.currency = undo["currency"]
        else:
            session.delete(price)
    elif field is F.SPLIT:
        split = session.get_one(SecuritySplit, (security.id, fact.day))
        if undo["ratio"] is None:
            session.delete(split)
        else:
            split.ratio = Decimal(undo["ratio"])
    elif field in FUND_COLUMNS:
        row = session.get_one(FundMetadata, security.id)
        if field is F.FEE and any(getattr(row, c) is not None for c in SOURCE_OF_FEE):
            undo = {c: old for c, old in undo.items() if c not in SOURCE_OF_FEE}  # described anew
        for column, old in undo.items():
            if old is not None and column == "as_of":
                old = date.fromisoformat(old)
            elif old is not None and column.endswith("_pct"):
                old = Decimal(old)
            setattr(row, column, old)
        if all(getattr(row, c) is None for c in (*FUND_COLUMNS.values(), "mgmt_fee_pct")):
            session.delete(row)
    else:
        tag = session.get_one(SecurityClassification, security.id)
        for column, old in undo.items():
            setattr(tag, column, old)
        tag.updated_at = datetime.now(UTC)
        if not (tag.asset_class or tag.region or tag.style or tag.manager):
            session.delete(tag)
    session.flush()
