"""What would stop or surprise a rebuild, as notes Data health shows before the user runs one:
report and price files missing from the raw store, and securities that a rebuild would merge
because they share a symbol (see `ingest/rebuild.py`)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.enums import CurrencySource, PriceUnit
from tik.db.models import Account, HoldingsSnapshot, Import, Security, Transaction
from tik.importers.manual import MANUAL_PREFIX
from tik.ingest.merge_securities import held_together
from tik.marketdata.price_files import PriceFileIssue, price_file_issues
from tik.notes import Note
from tik.reconcile.followups import account_label
from tik.reconcile.raw_audit import raw_audit


def securities_with_rows(session: Session, portfolio_id: int | None = None) -> set[int]:
    """Securities with a transaction or a holding (in a portfolio's accounts, or in any)."""
    found: set[int] = set()
    for model in (Transaction, HoldingsSnapshot):
        query = select(model.security_id).distinct().where(model.security_id.is_not(None))
        if portfolio_id is not None:
            query = query.join(Account, Account.id == model.account_id).where(
                Account.portfolio_id == portfolio_id
            )
        found |= {i for i in session.scalars(query) if i is not None}
    return found


def _security_params(security: Security) -> dict[str, object]:
    return {"security_id": security.id, "security_name": security.name}


def file_notes(session: Session, settings: Settings, portfolio_id: int) -> list[Note]:
    """Files a rebuild needs and the raw store no longer has (or can't read), for the portfolio:
    its reports (named by account and file) and the Maya price files it committed (named by
    security). Stored Maya prices no recorded file reproduces are listed too."""
    notes: list[Note] = []
    for m in raw_audit(session, settings, portfolio_id):
        account = session.get(Account, m.account_id) if m.account_id is not None else None
        label = account_label(session, account) if account else m.institution
        notes.append(
            Note(
                "raw_file_missing",
                f"{label}: the report file {m.file_name} is missing from the files tik keeps, so "
                "a rebuild can't run. Upload the same file again if you still have it.",
                account=account.display_name if account else label,
                file=m.file_name,
            )
        )
    held = securities_with_rows(session, portfolio_id)
    issues: list[tuple[PriceFileIssue, Security]] = []
    for issue in price_file_issues(session, settings, portfolio_id, held):
        security = session.get(Security, issue.security_id) if issue.security_id else None
        if security is None:
            continue
        # A file committed by this portfolio; one found by the migrate backfill (no portfolio)
        # and the prices no file reproduces concern whoever holds the security. Another
        # portfolio's file is none of this one's business (nor does it speak for its prices).
        if (issue.portfolio_id is not None and issue.portfolio_id != portfolio_id) or (
            issue.portfolio_id is None and security.id not in held
        ):
            continue
        issues.append((issue, security))
    named = {s.id for i, s in issues if i.kind != "not_recorded"}  # said once, by its file
    for issue, security in issues:
        if issue.kind == "not_recorded" and security.id in named:
            continue
        what = {
            "missing": "price file is missing from the files tik keeps",
            "unreadable": "price file can't be read",
            "not_recorded": "prices come from a Maya file tik doesn't have a record of",
        }[issue.kind]
        notes.append(
            Note(
                f"price_file_{issue.kind}",
                f"The Maya {what} for {security.name}, so a rebuild can't run. Upload the same "
                "file again if you still have it.",
                **_security_params(security),
            )
        )
    return notes


def _would_merge(older: Security, newer: Security) -> bool:
    """Whether the newer symbol-only security's rows would find the older one by symbol when
    imported again (`ImportService._by_symbol`): a coin only a coin, and a compatible currency
    (a currency that isn't report-stated, on either side, doesn't rule it out)."""
    if (older.price_unit is PriceUnit.CRYPTO) != (newer.price_unit is PriceUnit.CRYPTO):
        return False
    if older.price_unit is PriceUnit.CRYPTO:
        return True
    if len({older.currency, newer.currency} - {None}) <= 1:
        return True
    return (
        newer.currency_source is not CurrencySource.REPORT
        and older.currency_source is not CurrencySource.REPORT
    )


def same_symbol_pairs(session: Session, portfolio_id: int) -> list[tuple[Security, Security]]:
    """(older, newer) pairs of securities the portfolio holds rows of, with neither a TASE number
    nor an ISIN and the same symbol, that a rebuild would merge into the older one. Not two that
    an account holds on one day: a day has one row of a security."""
    held = securities_with_rows(session, portfolio_id)
    by_symbol: dict[str, list[Security]] = {}
    for s in session.scalars(
        select(Security)
        .where(
            Security.tase_number.is_(None),
            Security.isin.is_(None),
            Security.symbol.is_not(None),
            Security.id.in_(held),
        )
        .order_by(Security.id)
    ):
        by_symbol.setdefault(s.symbol or "", []).append(s)
    pairs = []
    for same in by_symbol.values():
        for i, newer in enumerate(same):
            older = next(
                (
                    o
                    for o in same[:i]
                    if _would_merge(o, newer) and not held_together(session, o.id, newer.id)
                ),
                None,
            )
            if older is not None:
                pairs.append((older, newer))
    return pairs


def same_symbol_notes(session: Session, portfolio_id: int) -> list[Note]:
    return [
        Note(
            "same_symbol_merge",
            f"{older.name} and {newer.name} are stored as two securities with the same symbol "
            f"({older.symbol}). A rebuild will merge them into one, with the older one's "
            "currency and prices.",
            **_security_params(older),
            other_id=newer.id,
            other_name=newer.name,
            symbol=older.symbol,
        )
        for older, newer in same_symbol_pairs(session, portfolio_id)
    ]


def manual_coin_rows(session: Session, portfolio_id: int) -> list[tuple[Security, int]]:
    """Coins (a security priced as crypto) that rows of a manual-history file sit on, in the
    portfolio, with the number of those rows. A manual file never names a coin (its securities
    are priced in major units), and an import today never joins a coin to a security a file
    didn't name as one: so these rows joined the coin under an older rule, and a rebuild would
    move them to a security of their own. Not merged by the rebuild on purpose: that would
    undo the rule that keeps a coin only Kraken's."""
    rows = session.execute(
        select(Transaction.security_id, func.count())
        .join(Account, Account.id == Transaction.account_id)
        .join(Import, Import.id == Transaction.import_id)
        .join(Security, Security.id == Transaction.security_id)
        .where(
            Account.portfolio_id == portfolio_id,
            Import.parser_version.startswith(MANUAL_PREFIX),
            Security.price_unit == PriceUnit.CRYPTO,
        )
        .group_by(Transaction.security_id)
        .order_by(Transaction.security_id)
    )
    return [(coin, n) for sid, n in rows if (coin := session.get(Security, sid)) is not None]


def manual_coin_notes(session: Session, portfolio_id: int) -> list[Note]:
    return [
        Note(
            "manual_row_on_coin",
            f"{coin.name} has {n} row(s) from a manual history file. A rebuild will move them to "
            "a security of their own, apart from the coin your exchange reports.",
            **_security_params(coin),
            rows=n,
        )
        for coin, n in manual_coin_rows(session, portfolio_id)
    ]
