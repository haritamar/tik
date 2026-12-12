"""A synthetic portfolio for the Playwright pages: invented reports imported through `tik import`
into a fresh data directory, and weekly manual prices up to today (no network).

Usage: uv run --project ../backend python e2e/seed.py DATA_DIR
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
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

    from sqlalchemy import select

    from tik.config import get_settings
    from tik.db.enums import ClaimField
    from tik.db.models import HoldingsSnapshot, Security
    from tik.db.session import open_database
    from tik.ingest import claims
    from tik.marketdata.edit import set_manual_price

    db = open_database(get_settings())
    with db.sessions() as session:
        for number, base in PRICES.items():
            security = session.scalars(select(Security).where(Security.tase_number == number)).one()
            day, week = date(2024, 12, 1), 0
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
