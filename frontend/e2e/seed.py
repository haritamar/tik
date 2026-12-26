"""A synthetic portfolio for the Playwright pages: invented reports imported through `tik import`
into a fresh data directory, and weekly manual prices up to today (no network). A second portfolio
has monthly statements from before its transactions (questions.spec.ts).

Usage: uv run --project ../backend python e2e/seed.py DATA_DIR
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

SYNTHETIC = Path(__file__).resolve().parents[2] / "backend" / "tests" / "synthetic"
PORTFOLIO = "Demo"
FILES = [
    ["otsar_transactions.xls", "otsar_holdings.xlsx"],
    ["phoenix_yearly.pdf", "phoenix_quarterly.pdf", "phoenix_current.pdf"],
]
# Invented prices (agorot), rising a little each week so the chart has a slope.
PRICES = {"2222222": Decimal(1500), "1111111": Decimal(100)}

# The second portfolio: an Otsar account of its own (invented), whose fund went from 10 units to 100
# between its two statements at about the same value, and whose transactions begin on 01/04/2024.
OLD_PORTFOLIO = "Old statements"
BRANCH, ACCOUNT = "321", "87654"
FUND = ("6111111", "קרן מתפצלת סינתטית")
FUND_GROUP = "קרנות נאמנות"
STATEMENTS = [  # day, units, price (agorot)
    (date(2024, 1, 31), Decimal(10), Decimal(10000)),
    (date(2024, 2, 29), Decimal(100), Decimal(1050)),
]
OLD_PRICE = Decimal(1100)  # of the first exact day; a little more each week

# Rows an assistant prepared (addedRows.spec.ts): one portfolio per language, each with a manual
# account whose history covers the first quarter of 2025, a buy saved by hand, a batch an
# assistant sent that is saved already (to be removed), and one that waits.
ADDED_PORTFOLIOS = {"he": "Assistant rows he", "en": "Assistant rows en"}
ADDED_NUMBERS = {"he": "91001", "en": "91002"}
# Each holds a security of its own, so that none is held by several portfolios (the admin is
# asked about those, which the other specs of this server don't expect).
ADDED_SECURITIES = {"he": "3333331", "en": "3333332"}
ADDED_SOURCE = "Insurance bill, email of 03/05 with a rather long description of its own"

# A property's values an assistant prepared (addedValues.spec.ts): again a portfolio per language,
# each with a property that has a purchase and an appraisal, and a batch of three values that waits,
# the first of the kind and day of that appraisal.
VALUES_PORTFOLIOS = {"he": "Assistant values he", "en": "Assistant values en"}
VALUES_SOURCE = "Appraisal for the bank, email of 03/05 with a rather long description of its own"

# A mortgage's yearly statement an assistant prepared (addedMortgage.spec.ts): again a portfolio per
# language, each with a property bought in 2022 and a statement of 2023, of two loans, that waits.
MORTGAGE_PORTFOLIOS = {"he": "Assistant mortgage he", "en": "Assistant mortgage en"}
MORTGAGE_SOURCE = "Yearly mortgage statement of 2023, with a rather long description of its own"
MORTGAGE_YEAR = 2023
# Each loan's number, and its principal and interest a month and what is owed at the year's end.
LOANS = [
    ("12-3456789-01", Decimal(1000), Decimal(500), Decimal(388000)),
    ("12-3456789-02", Decimal(700), Decimal("300.50"), Decimal(200000)),
]


def old_files(folder: Path) -> list[Path]:
    """The second portfolio's reports: two statements, a transactions export, a holdings report."""
    from tik.demo.writers import sheets

    number, name = FUND
    start, end = date(2024, 4, 1), date(2024, 6, 30)
    bought, price = Decimal(20), Decimal(1120)
    buy = sheets.OtsarTx(
        date(2024, 5, 6), "קניה בבורסה", FUND, bought, price, -bought * price / 100
    )
    folder.mkdir()
    out = {
        f"statement_{day:%Y_%m}.xls": sheets.otsar_statement_xls(
            [("קרנות", number, name, units, at, 'ש"ח', None, None)],
            branch=BRANCH,
            account=ACCOUNT,
            day=day,
            value_of=lambda _number, units, at, _currency: (units * at / 100, units * at / 100),
        )
        for day, units, at in STATEMENTS
    }
    out["transactions.xls"] = sheets.otsar_transactions_xls(
        [buy], branch=BRANCH, account=ACCOUNT, period=(start, end), exported=date(2024, 7, 1)
    )
    out["holdings.xlsx"] = sheets.otsar_holdings_xlsx(
        [(FUND_GROUP, number, name, STATEMENTS[-1][1] + bought, Decimal(1126), OLD_PRICE)],
        branch=BRANCH,
        account=ACCOUNT,
        day=end,
        cash=Decimal(0),
        usd_rate=Decimal("3.5"),
    )
    for file_name, content in out.items():
        (folder / file_name).write_bytes(content)
    return [folder / file_name for file_name in out]


def assistant_rows(session: object, settings: object, language: str) -> None:
    """A portfolio with an account, a saved row, a saved batch and a batch that waits: the staged
    one has a row like the saved one, a row that couldn't be read, a plain row, and a total that
    doesn't agree with its rows."""
    from sqlalchemy.orm import Session

    from tik.api.previews import build_preview, previewed, store_preview_on
    from tik.config import Settings
    from tik.db.enums import Institution
    from tik.db.models import Portfolio
    from tik.importers.added import write
    from tik.importers.base import ReportFile
    from tik.ingest.added_rows import ASSISTANT
    from tik.ingest.staging import ImportService

    assert isinstance(session, Session) and isinstance(settings, Settings)
    portfolio = Portfolio(name=ADDED_PORTFOLIOS[language])
    session.add(portfolio)
    session.flush()
    service = ImportService(session, settings, portfolio.id, today=date.today())
    csv = "\n".join(
        [
            "tik manual history,1",
            "institution,otsar",
            f"account number,{ADDED_NUMBERS[language]}",
            "covers,01/01/2025,31/03/2025",
            "",
            "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
            f"10/02/2025,buy,{ADDED_SECURITIES[language]},Invented ETF,10,15,ILS,,,,",
        ]
    )
    history = service.stage(ReportFile("history.csv", csv.encode("utf-8-sig")))
    account = service.create_account(history.id, "Savings")
    service.commit(history.id)

    def batch(source: str, rows: list[dict[str, object]], **more: object) -> bytes:
        return write(
            account=account.id,
            institution=Institution.OTSAR,
            source=source,
            rows=rows,
            **more,  # type: ignore[arg-type]
        )

    def buy(day: str, quantity: str, price: str | None, **more: object) -> dict[str, object]:
        return {
            "date": day,
            "action": "buy",
            "security": ADDED_SECURITIES[language],
            "name": "Invented ETF",
            "quantity": quantity,
            "price": price,
            "currency": "ILS",
            **more,
        }

    saved = service.stage(
        ReportFile(
            "Water bill, scanned.json", batch("Water bill, scanned", [buy("2025-02-20", "2", "17")])
        ),
        added=True,
    )
    saved.summary_json = {**(saved.summary_json or {}), ASSISTANT: "Helper"}
    service.commit(saved.id)
    waiting = service.stage(
        ReportFile(
            f"{ADDED_SOURCE}.json",
            batch(
                ADDED_SOURCE,
                [
                    buy("2025-02-12", "10", "15", source_text="Bought 10 at 15.00 on 12/02"),
                    buy(
                        "2025-02-25",
                        "4",
                        None,
                        source_text="Bought 4 at (smudged)",
                        unclear=["price"],
                    ),
                    buy("2025-03-05", "5", "20", source_text="Bought 5 at 20.00 on 05/03"),
                ],
                rows_seen=3,
                totals=[{"what": "buy", "currency": "ILS", "amount": "999"}],
            ),
        ),
        added=True,
    )
    waiting.connection_id = None
    waiting.ready_at = waiting.imported_at
    waiting.summary_json = {**(waiting.summary_json or {}), ASSISTANT: "Helper"}
    session.flush()
    store_preview_on(waiting, build_preview(service, waiting, previewed(service, waiting)), by=None)
    session.commit()


def assistant_values(session: object, settings: object, language: str) -> None:
    """A portfolio with a property and a batch of its values that waits: one that the property has
    already (with another amount), one of a month alone, and a plain one."""
    from sqlalchemy.orm import Session

    from tik.api.previews import build_preview, previewed, store_preview_on
    from tik.config import Settings
    from tik.db.enums import Occupancy, PropertyValueKind
    from tik.db.models import Portfolio
    from tik.importers.added_values import write
    from tik.importers.base import ReportFile
    from tik.ingest.added_rows import ASSISTANT
    from tik.ingest.staging import ImportService
    from tik.properties import Value, add_property, set_value

    assert isinstance(session, Session) and isinstance(settings, Settings)
    today = date.today()
    portfolio = Portfolio(name=VALUES_PORTFOLIOS[language])
    session.add(portfolio)
    session.flush()
    home = add_property(
        session,
        portfolio,
        name="Example Street 1",
        country="IL",
        occupancy=Occupancy.LIVED_IN,
        first=Value(date(2022, 1, 1), Decimal(1000000), PropertyValueKind.PURCHASE),
        today=today,
        index_series=None,
    )
    appraised = Value(date(2024, 3, 10), Decimal(1150000), PropertyValueKind.APPRAISAL)
    set_value(session, home, appraised, today)
    session.commit()

    service = ImportService(session, settings, portfolio.id, today=today)
    values: list[dict[str, object]] = [
        {
            "date": "2024-03-10",
            "kind": "appraisal",
            "currency": "ILS",
            "amount": "1180000",
            "source_text": "Market value on 10/03/2024: 1,180,000",
        },
        {
            "date": "2024-06-01",
            "month_only": True,
            "kind": "tax_assessment",
            "currency": "ILS",
            "amount": "1200000",
        },
        {
            "date": "2025-02-01",
            "kind": "known_value",
            "currency": "ILS",
            "amount": "1250000",
        },
    ]
    waiting = service.stage_values(
        ReportFile(
            f"{VALUES_SOURCE}.json",
            write(account=home.account_id, source=VALUES_SOURCE, values=values),
        )
    )
    waiting.ready_at = waiting.imported_at
    waiting.summary_json = {**(waiting.summary_json or {}), ASSISTANT: "Helper"}
    session.flush()
    store_preview_on(waiting, build_preview(service, waiting, previewed(service, waiting)), by=None)
    session.commit()


def loan_figures(principal: Decimal, interest: Decimal, owed: Decimal) -> list[dict[str, object]]:
    """Every figure tik needs of a loan, each with the document's words; the rest are 0."""
    from tik.importers.added_mortgage import LOAN_FIGURES, MONTHS

    month = principal + interest
    stated = dict.fromkeys(MONTHS, month) | {
        "paid": month * 12,
        "principal": principal * 12,
        "interest": interest * 12,
        "parts": month * 12,
        "owed_principal": owed,
        "owed": owed,
    }
    figures: list[dict[str, object]] = []
    for name in LOAN_FIGURES:
        amount = stated.get(name, Decimal(0))
        words = f"The line of {name} in the bank's table of the loan's year: {amount:,.2f}"
        figures.append({"name": name, "amount": f"{amount:f}", "source_text": words})
    return figures


def assistant_mortgage(session: object, settings: object, language: str) -> None:
    """A portfolio with a property and a yearly statement of its mortgage that waits."""
    from sqlalchemy.orm import Session

    from tik.api.previews import build_preview, previewed, store_preview_on
    from tik.config import Settings
    from tik.db.enums import Occupancy, PropertyValueKind
    from tik.db.models import Portfolio
    from tik.importers.added_mortgage import write_statement
    from tik.importers.base import ReportFile
    from tik.ingest.added_rows import ASSISTANT
    from tik.ingest.staging import ImportService
    from tik.properties import Value, add_property

    assert isinstance(session, Session) and isinstance(settings, Settings)
    today = date.today()
    portfolio = Portfolio(name=MORTGAGE_PORTFOLIOS[language])
    session.add(portfolio)
    session.flush()
    home = add_property(
        session,
        portfolio,
        name="Example Street 2",
        country="IL",
        occupancy=Occupancy.LIVED_IN,
        first=Value(date(2022, 1, 1), Decimal(1000000), PropertyValueKind.PURCHASE),
        today=today,
        index_series=None,
    )
    session.commit()

    service = ImportService(session, settings, portfolio.id, today=today)
    statement = write_statement(
        account=home.account_id,
        source=MORTGAGE_SOURCE,
        year=MORTGAGE_YEAR,
        balance_date=f"{MORTGAGE_YEAR}-12-31",
        loans=[(number, loan_figures(*amounts)) for number, *amounts in LOANS],
    )
    waiting = service.stage_mortgage(ReportFile(f"{MORTGAGE_SOURCE}.json", statement))
    waiting.ready_at = waiting.imported_at
    waiting.summary_json = {**(waiting.summary_json or {}), ASSISTANT: "Helper"}
    session.flush()
    store_preview_on(waiting, build_preview(service, waiting, previewed(service, waiting)), by=None)
    session.commit()


def tik(*args: str) -> None:
    # `tik import` asks before creating the portfolio and before each commit: answer yes.
    answers = "y\n" * 50
    subprocess.run(["tik", *args], input=answers, text=True, check=True, stdout=subprocess.DEVNULL)


def main(data_dir: str) -> None:
    os.environ["TIK_DATA_DIR"] = data_dir
    shutil.rmtree(data_dir, ignore_errors=True)
    Path(data_dir).mkdir(parents=True)
    tik("migrate")
    for files in FILES:
        tik("import", *(str(SYNTHETIC / f) for f in files), "--portfolio", PORTFOLIO)
    with tempfile.TemporaryDirectory() as temp:
        files = old_files(Path(temp) / "old")
        tik("import", *map(str, files), "--portfolio", OLD_PORTFOLIO)

    from sqlalchemy import select

    from tik.config import get_settings
    from tik.db.enums import ClaimField
    from tik.db.models import HoldingsSnapshot, Security
    from tik.db.session import open_database
    from tik.ingest import claims
    from tik.marketdata.edit import set_manual_price

    db = open_database(get_settings())
    with db.sessions() as session:
        firsts = {number: (date(2024, 12, 1), base) for number, base in PRICES.items()}
        firsts[FUND[0]] = (date(2024, 3, 31), OLD_PRICE)  # the opening position's day
        for number, (first, base) in firsts.items():
            security = session.scalars(select(Security).where(Security.tase_number == number)).one()
            day, week = first, 0
            while day <= date.today():
                set_manual_price(session, security, day, base + week * 2)
                day, week = day + timedelta(days=7), week + 1
            set_manual_price(session, security, date.today(), base + week * 2)
        # A question for the admin about a shared security (questions.spec.ts): a symbol a report
        # gives for one that has none.
        fund = session.scalars(select(Security).where(Security.tase_number == "1111111")).one()
        source = session.scalars(
            select(HoldingsSnapshot.import_id).where(HoldingsSnapshot.security_id == fund.id)
        ).first()
        assert source is not None and fund.symbol is None
        claims.record(session, fund.id, ClaimField.SYMBOL, "ZZFUND", source)
        session.commit()
        for language in ADDED_PORTFOLIOS:
            assistant_rows(session, get_settings(), language)
        for language in VALUES_PORTFOLIOS:
            assistant_values(session, get_settings(), language)
        for language in MORTGAGE_PORTFOLIOS:
            assistant_mortgage(session, get_settings(), language)
    db.close()


if __name__ == "__main__":
    main(sys.argv[1])
