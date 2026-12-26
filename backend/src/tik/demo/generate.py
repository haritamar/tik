"""The demo portfolio's reports: about five years of an invented saver's files, ending today.

`generate(today, book)` writes the same files a user would upload, with the writers the tests'
fixtures use. Everything in them is invented: the accounts, the amounts, the employer. Dates follow
from `today` and quantities from the prices, so two runs on one day give the same bytes.

Each account below is a ledger: its rows are added in time order, and its holdings and cash are
what the rows leave, so the reports agree with each other as real ones do. What the demo leaves for
the user to answer is in `Demo.arrivals`, `Demo.quiet` and the open ends described there.
See docs/plan/20-demo-portfolio.md.
"""

from __future__ import annotations

from datetime import date, timedelta

from tik.demo import catalog
from tik.demo.brokers import bank, broker, coins, dollars_account, provident_funds, study_fund
from tik.demo.homes import homes
from tik.demo.ledger import CENT, Book, Clock, Demo
from tik.demo.savings import both_policies, old_pension, pension
from tik.demo.writers import feeds


def generate(today: date, book: Book) -> Demo:
    """The demo's accounts, files and answers as of `today`."""
    demo, clock = Demo(), Clock(today)
    bank(demo, clock, book)
    broker(demo, clock, book)
    study_fund(demo, clock, book)
    provident_funds(demo, clock, book)
    dollars_account(demo, clock, book)
    coins(demo, clock, book)
    pension(demo, clock, old_pension(demo, clock))
    both_policies(demo, clock)
    homes(demo, clock)
    demo.tags = {  # they overlap, as a person's do
        "טווח ארוך": (catalog.SP500, catalog.WORLD, catalog.VT, catalog.TA125),
        "ישראל": (catalog.TA125, catalog.SHARE, catalog.BONDS, catalog.BOND),
        "סולידי": (catalog.TBILLS, catalog.BONDS, catalog.BOND, catalog.CASH_FUND),
    }
    days = (clock.start + timedelta(days=n) for n in range((today - clock.start).days + 1))
    trading = [d for d in days if d.weekday() < 4]
    prices = {d: book.price(catalog.FUND, d).quantize(CENT) for d in trading}
    demo.fund_prices = feeds.maya_prices_csv(catalog.FUND.key, prices)
    prices = {d: book.price(catalog.BOND, d).quantize(CENT) for d in trading}
    demo.bond_prices = feeds.tase_history_csv(catalog.BOND.name, prices)
    return demo
