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
    db.close()


if __name__ == "__main__":
    main(sys.argv[1])
