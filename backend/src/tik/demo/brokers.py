"""The demo's bank and brokers: Otsar Ha-Hayal, Excellence, Spark, Interactive Brokers, Kraken."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_DOWN
from decimal import Decimal as D

from tik.db.enums import AccountKind
from tik.demo import catalog
from tik.demo.catalog import Holding
from tik.demo.ledger import (
    CENT,
    Arrival,
    Book,
    Clock,
    Demo,
    DemoAccount,
    DemoFile,
    Units,
    add_months,
    calendar_years,
    cents,
    trading_day,
    units,
    windows,
)
from tik.demo.writers import feeds, sheets
from tik.demo.writers.pdf import total

OTSAR_BRANCH, OTSAR_ACCOUNT = "999", "000001"
EXCELLENCE_ACCOUNT = "999-000001"
IBKR_ACCOUNT = "U0000000"
QUIET_DAYS = 12  # Excellence's transactions end this long before its holdings report
SPARK_MISSING = 3  # months of Spark's statements the demo doesn't have

# --- the bank: securities whose cash is in the checking account ----------------------------------


def bank(demo: Demo, clock: Clock, book: Book) -> None:
    """Otsar Ha-Hayal: six months typed by hand, then yearly exports up to today, and the holdings
    today, with a share that pays dividends and a bond that pays interest. World shares are moved to
    the broker (confirmed); Tel Aviv shares leave for an account that isn't in tik, which stays a
    question."""
    demo.accounts.append(DemoAccount("bank", "תיק ניירות ערך בבנק"))
    official = _first_export(clock, book)
    rows: list[sheets.OtsarTx] = []
    owned = Units(book)
    sent_on = clock.in_month(add_months(clock.start, 39), 12)
    open_on = clock.in_month(add_months(clock.today, -4), 12)
    assert sent_on is not None and open_on is not None

    def trade(
        day: date, holding: Holding, quantity: D, fee: D = D(0), tax: D = D(0), *, on: bool = True
    ) -> None:
        """A purchase (or, with a negative quantity, a sale), on the exchange or off it."""
        price = book.price(holding, day)
        where = "בבורסה" if on else "מחוץ לבורסה"
        action = f"{'קניה' if quantity > 0 else 'מכירה'} {where}"
        gross = cents(-quantity * price / 100)
        security = (holding.key, holding.name)
        rows.append(
            sheets.OtsarTx(day, action, security, quantity, price, gross, -fee, tax_il=-tax)
        )
        if quantity > 0:
            owned.add(holding, day, quantity, quantity * price)
        else:
            owned.remove(holding, day, -quantity)

    def buy(day: date, holding: Holding, money: int, *, on: bool = True) -> None:
        quantity = max(D(1), units(D(money) * 100, book.price(holding, day)))
        fee = max(D(5), cents(quantity * book.price(holding, day) / 100 * D("0.0008")))
        trade(day, holding, quantity, fee if on else D(0), on=on)

    def send(day: date, holding: Holding, part: int) -> D:
        """Move one part in `part` of the units out."""
        quantity = (owned.on(holding, day) / part).to_integral_value(ROUND_DOWN)
        price = book.price(holding, day)
        name = "העברה חיצונית מח-ן"
        rows.append(
            sheets.OtsarTx(day, name, (holding.key, holding.name), -quantity, price, D(0), D(-25))
        )
        rows.append(sheets.OtsarTx(day, name, None, D(0), D(0), D(0), D(-10)))  # the order's fee
        owned.remove(holding, day, quantity)
        return quantity

    def paid(day: date, action: str, holding: Holding, part: str, tax: str) -> None:
        """Income of `part` of what is held, less tax at the rate `tax`."""
        price = book.price(holding, day)
        gross = cents(owned.on(holding, day) * price / 100 * D(part))
        security = (holding.key, holding.name)
        rows.append(sheets.OtsarTx(day, action, security, D(0), D(0), gross,
                                   tax_il=-cents(gross * D(tax))))  # fmt: skip

    for n, month in clock.months():
        if n == 0:
            buy(trading_day(month.replace(day=3)), catalog.TBILLS, 60000)
            buy(trading_day(month.replace(day=3)), catalog.WORLD, 25000)
            buy(trading_day(month.replace(day=4)), catalog.SHARE, 12000)
        if (day := clock.in_month(month, 5)) is not None:
            if n % 2 == 0:
                buy(day, catalog.SP500, 9000)
            else:
                buy(day, catalog.TA125, 4000)
            if n % 3 == 1:
                buy(day, catalog.BONDS, 5000)
        if n % 6 == 2 and (day := clock.in_month(month, 9)) is not None:
            buy(day, catalog.FUND, 6000, on=False)
        if n % 18 == 15 and (day := clock.in_month(month, 10)) is not None:
            trade(day, catalog.TBILLS, -units(D(1500000), book.price(catalog.TBILLS, day)),
                  D("12.00"), D("94.50"))  # fmt: skip
        if n % 24 == 7 and (day := clock.in_month(month, 11)) is not None:
            buy(day, catalog.BOND, 15000)
        if n % 12 == 8 and n > 8 and (day := clock.in_month(month, 16)) is not None:
            paid(day, "ריבית", catalog.BOND, "0.0325", "0.15")
        if n % 6 == 4 and n > 6 and (day := clock.in_month(month, 17)) is not None:
            paid(day, "דיבידנד", catalog.SHARE, "0.022", "0.25")
        if n % 12 == 11 and (day := clock.in_month(month, 18)) is not None:
            # The bank corrects the year's tax: back in one year, more to pay in the next.
            corrected = D("36.40") if n % 24 == 11 else D("-21.15")
            security = (catalog.SHARE.key, catalog.SHARE.name)
            rows.append(sheets.OtsarTx(day, "תיקון מס ר", security, D(0), D(0), corrected))
        if n >= 24 and n % 2 == 0 and (day := clock.in_month(month, 13)) is not None:
            buy(day, catalog.CASH_FUND, 3000, on=False)
        if month <= sent_on < add_months(month, 1):
            moved = send(sent_on, catalog.WORLD, 2)
            demo.arrivals.append(Arrival("bank", "broker", catalog.WORLD, moved, sent_on))
        if month <= open_on < add_months(month, 1):
            send(open_on, catalog.TA125, 5)
        if month >= official and month.month % 3 == 0:
            day = add_months(month, 1) - timedelta(days=1)
            if day <= clock.today:
                fee, tax = D("-18.00"), D("-3.24")
                rows.append(sheets.OtsarTx(day, "דמי נהול פקדון ניע", None, D(0), D(0), D(0),
                                           fee, fee, tax_il=tax))  # fmt: skip
    for b in owned.bonuses(clock.today):
        security = (b.holding.key, b.holding.name)
        rows.append(sheets.OtsarTx(b.day, "קניה מחוץ לבורסה", security, b.quantity, D(0), D(0)))
    rows.sort(key=lambda t: t.day)

    if official > clock.start:
        history = _manual_history(rows, clock.start, official)
        demo.files.append(DemoFile("bank-first-months.csv", history, "bank"))
    for start, end in windows(official, clock.today, 12):
        data = sheets.otsar_transactions_xls(
            [t for t in rows if start <= t.day <= end],
            period=(start, end),
            exported=clock.today,
            branch=OTSAR_BRANCH,
            account=OTSAR_ACCOUNT,
        )
        demo.files.append(DemoFile(f"otsar-transactions-{start}-{end}.xls", data, "bank"))
    groups = {
        catalog.FUND: "קרנות נאמנות",
        catalog.CASH_FUND: "קרנות נאמנות",
        catalog.BOND: "אג״ח",  # what makes it a bond: no other file says so
    }
    holdings = [
        (groups.get(h, "ניע ישראלים"), h.key, h.name, quantity, book.price(h, clock.today),
         cents(average))
        for h, quantity, average in owned.held(clock.today)
    ]  # fmt: skip
    holdings.sort(key=lambda h: h[0], reverse=True)
    data = sheets.otsar_holdings_xlsx(
        holdings,
        day=clock.today,
        cash=D("18250.40"),
        usd_rate=book.rate("USD", clock.today),
        branch=OTSAR_BRANCH,
        account=OTSAR_ACCOUNT,
    )
    demo.files.append(DemoFile(f"otsar-holdings-{clock.today}.xlsx", data, "bank"))


def _first_export(clock: Clock, book: Book) -> date:
    """The bank's exports start after six months of manual history, or with the month of the
    first split before that: a manual file can't hold a purchase that cost nothing."""
    usual = add_months(clock.start, 6)
    days = [day for h in catalog.HOLDINGS for day, _ in book.splits(h) if day >= clock.start]
    return min(usual, min(days, default=usual).replace(day=1))


def _manual_history(rows: list[sheets.OtsarTx], start: date, official: date) -> bytes:
    """The purchases before the bank's first export, typed into tik's manual history file."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["tik manual history", "1"])
    writer.writerow(["institution", "otsar"])
    writer.writerow(["account number", f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}"])
    writer.writerow(["covers", sheets.dmy(start), sheets.dmy(official - timedelta(days=1))])
    writer.writerow([])
    writer.writerow(["date", "action", "security", "name", "quantity", "price", "currency",
                     "amount", "fee", "tax", "note"])  # fmt: skip
    for t in rows:
        if t.day < official:
            assert t.security is not None and t.quantity > 0  # only purchases that early
            writer.writerow([sheets.dmy(t.day), "buy", *t.security, t.quantity, t.price / 100,
                             "ILS", -t.gross, -t.fee or "", "", ""])  # fmt: skip
    return out.getvalue().encode("utf-8-sig")


# --- brokers that hold their own cash ------------------------------------------------------------


def broker(demo: Demo, clock: Clock, book: Book) -> None:
    """Excellence, from the third year: monthly deposits, exports of three months each, and an
    end-of-day report whose last days have no export and are confirmed as quiet."""
    demo.accounts.append(DemoAccount("broker", "תיק מסחר עצמאי"))
    opened = add_months(clock.start, 30)
    last = clock.today - timedelta(days=QUIET_DAYS)
    recent = [d for h in catalog.HOLDINGS for d, _ in book.splits(h) if last < d <= clock.today]
    last = max([last, *recent])  # days with a split in them aren't quiet
    rows: list[sheets.ExcTx] = []
    owned = Units(book)
    cash = D(0)
    for n, month in clock.months(30, last):
        if (day := clock.in_month(month, 2, last)) is not None:
            amount = D(20000) if n == 30 else D(4000)
            rows.append(sheets.ExcTx(day, "העברה", ("-", "העברה"), amount, D(1), amount))
            cash += amount
        if (day := clock.in_month(month, 7, last)) is not None:
            holding = catalog.EMERGING if n % 3 == 1 else catalog.WORLD
            price, fee = book.price(holding, day), D("7.50")
            quantity = units((cash - 1000) * 100, price)
            if quantity > 0:
                gross = cents(quantity * price / 100)
                rows.append(sheets.ExcTx(day, "ק/רצף", (holding.key, holding.name), quantity,
                                         price, gross, fee))  # fmt: skip
                cash -= gross + fee
                owned.add(holding, day, quantity, quantity * price)
        if n % 3 == 0 and (day := clock.in_month(month, 20, last)) is not None:
            interest, tax = D("21.60"), D("5.40")
            rows.append(sheets.ExcTx(day, "ריבית", ("9999905", "פחק בבנק"), D(0), D(0), interest,
                                     tax_il=tax))  # fmt: skip
            cash += interest - tax
    for arrival in demo.arrivals:  # units the broker holds and its exports don't explain
        cost = arrival.quantity * book.price(arrival.holding, arrival.day)
        owned.add(arrival.holding, arrival.day, arrival.quantity, cost)
    for b in owned.bonuses(last):
        security = (b.holding.key, b.holding.name)
        rows.append(sheets.ExcTx(b.day, "ק/רצף", security, b.quantity, D(0), D(0)))
    rows.sort(key=lambda t: t.day)
    for start, end in windows(opened, last, 3):
        data = sheets.excellence_transactions_xlsx(
            [t for t in rows if start <= t.day <= end],
            account=EXCELLENCE_ACCOUNT,
            period=(start, end),
            produced=clock.today,
        )
        demo.files.append(DemoFile(f"excellence-transactions-{start}-{end}.xlsx", data, "broker"))
    lines = [
        (h.name, h.key, quantity, cents(average), price, cents(quantity * price / 100))
        for h, quantity, average in owned.held(clock.today)
        for price in [book.price(h, clock.today)]
    ]
    lines.append(("יתרת מזומן שקלי", "-", cash, D(1), D(0), cash))
    data = sheets.excellence_end_of_day_xlsx(
        lines,
        account=EXCELLENCE_ACCOUNT,
        as_of=sheets.dmy(clock.today),
        last_action=max(t.day for t in rows),
        produced=clock.today,
    )
    demo.files.append(DemoFile(f"excellence-end-of-day-{clock.today}.xlsx", data, "broker"))
    if last < clock.today:
        demo.quiet.append("broker")


def study_fund(demo: Demo, clock: Clock, book: Book) -> None:
    """Spark, a study fund: a file per calendar year. Its last months' statements are missing on
    purpose, so Data Health has an account that waits for a report."""
    demo.accounts.append(DemoAccount("study", "קרן השתלמות בניהול אישי", AccountKind.HISHTALMUT))
    start = add_months(clock.start, 3)
    last = add_months(clock.today, 1 - SPARK_MISSING) - timedelta(days=1)
    holding = catalog.EUROPE
    rows: list[sheets.SparkTx] = []
    owned, cash = Units(book), D(0)
    balances: dict[int, D] = {}  # by year, what its last row left
    for _, month in clock.months(3, last):
        if (day := clock.in_month(month, 6, last)) is not None:
            rows.append(sheets.SparkTx(day, "העברה מזומן בשח", "הפקדה", D(1571)))
            cash += 1571
        if (day := clock.in_month(month, 14, last)) is not None:
            price, fee = book.price(holding, day), D("3.00")
            quantity = units((cash - 100) * 100, price)
            if quantity > 0:
                amount = -(cents(quantity * price / 100) + fee)
                rows.append(sheets.SparkTx(day, "קניה רצף", holding.name, amount, quantity, price,
                                           fee, holding.key))  # fmt: skip
                owned.add(holding, day, quantity, quantity * price)
                cash += amount
        if (day := clock.in_month(month, 22, last)) is not None:
            text = f"דמי ניהול {month:%m/%Y}"
            rows.append(sheets.SparkTx(day, "דמי ניהול מזומן בשח", text, D("-9.90")))
            cash -= D("9.90")
        balances[month.year] = cash
    for b in owned.bonuses(last):
        rows.append(sheets.SparkTx(b.day, "הטבה", holding.name, D(0), b.quantity, D(0), D(0),
                                   holding.key))  # fmt: skip
    rows.sort(key=lambda t: t.day)
    for first, end in calendar_years(start, last):
        data = sheets.spark_transactions_xlsx(
            [t for t in rows if first <= t.day <= end],
            fund=holding.key,
            start_balance=balances.get(first.year - 1, D(0)),
        )
        name = f"spark-transactions-{first.year}.xlsx"
        demo.files.append(DemoFile(name, data, "study", period=(first, end)))
    price = book.price(holding, last)
    held = owned.on(holding, last)
    value = cents(held * price / 100)
    share = (value / (value + cash) * 100).quantize(CENT, ROUND_DOWN)
    data = sheets.spark_holdings_xlsx(
        [(holding.key, holding.name, "IMAE", held, price, cents(owned.cost[holding] / 100), share)]
    )
    demo.files.append(DemoFile(f"spark-holdings-{last}.xlsx", data, "study", as_of=last))


def provident_funds(demo: Demo, clock: Clock, book: Book) -> None:
    """Two more accounts at Spark, up to date: a provident fund and an investment provident fund,
    both run by the holder."""
    _provident(demo, clock, book, DemoAccount("gemel", "קופת גמל בניהול אישי", AccountKind.GEMEL),
               (catalog.WORLD, catalog.GOLD), since=8, deposit=D(1200))  # fmt: skip
    _provident(demo, clock, book,
               DemoAccount("invest", "קופת גמל להשקעה", AccountKind.GEMEL_LEHASHKAA),
               (catalog.SP500, catalog.EMERGING), since=26, deposit=D(2000))  # fmt: skip


def _provident(
    demo: Demo,
    clock: Clock,
    book: Book,
    account: DemoAccount,
    holdings: tuple[Holding, Holding],
    *,
    since: int,
    deposit: D,
) -> None:
    """Monthly deposits from the `since`-th month, which buy the first fund, and the second one
    every third month; a handling fee each quarter. A file per calendar year, and the holdings."""
    demo.accounts.append(account)
    rows: list[sheets.SparkTx] = []
    owned, cash = Units(book), D(0)
    balances: dict[int, D] = {}  # by year, what its last row left
    for n, month in clock.months(since):
        if (day := clock.in_month(month, 4)) is not None:
            rows.append(sheets.SparkTx(day, "העברה מזומן בשח", "הפקדה", deposit))
            cash += deposit
        if (day := clock.in_month(month, 11)) is not None:
            holding = holdings[n % 3 == 2]
            price, fee = book.price(holding, day), D("3.00")
            quantity = units((cash - 100) * 100, price)
            if quantity > 0:
                amount = -(cents(quantity * price / 100) + fee)
                rows.append(sheets.SparkTx(day, "קניה רצף", holding.name, amount, quantity, price,
                                           fee, holding.key))  # fmt: skip
                owned.add(holding, day, quantity, quantity * price)
                cash += amount
        if n % 3 == 0 and (day := clock.in_month(month, 24)) is not None:
            rows.append(sheets.SparkTx(day, "דמי טפול מזומן בשח", "דמי טיפול", D("-15.00")))
            cash -= 15
        balances[month.year] = cash
    for b in owned.bonuses(clock.today):
        rows.append(sheets.SparkTx(b.day, "הטבה", b.holding.name, D(0), b.quantity, D(0), D(0),
                                   b.holding.key))  # fmt: skip
    rows.sort(key=lambda t: t.day)
    # Before a year's first row its file would say nothing, not even whose it is: the last one
    # with rows then runs to today.
    years = [(a, b) for a, b in calendar_years(add_months(clock.start, since), clock.today)
             if any(a <= t.day <= b for t in rows)]  # fmt: skip
    years[-1] = (years[-1][0], clock.today)
    for first, end in years:
        data = sheets.spark_transactions_xlsx(
            [t for t in rows if first <= t.day <= end],
            fund=holdings[0].key,
            start_balance=balances.get(first.year - 1, D(0)),
        )
        name = f"spark-{account.key}-transactions-{first.year}.xlsx"
        demo.files.append(DemoFile(name, data, account.key, period=(first, end)))
    held = [(h, quantity, book.price(h, clock.today)) for h, quantity, _ in owned.held(clock.today)]
    worth = cash + total(cents(quantity * price / 100) for _, quantity, price in held)
    lines = [
        (h.key, h.name, "", quantity, price, cents(owned.cost[h] / 100),
         (quantity * price / worth).quantize(CENT, ROUND_DOWN))
        for h, quantity, price in held
    ]  # fmt: skip
    name = f"spark-{account.key}-holdings-{clock.today}.xlsx"
    data = sheets.spark_holdings_xlsx(lines)
    demo.files.append(DemoFile(name, data, account.key, as_of=clock.today))


def dollars_account(demo: Demo, clock: Clock, book: Book) -> None:
    """Interactive Brokers, from the second year: shekels sent each quarter, converted to dollars
    and invested in two funds, in a Flex report per year up to yesterday."""
    demo.accounts.append(DemoAccount("dollars", "חשבון דולרי"))
    opened, last = add_months(clock.start, 14), clock.today - timedelta(days=1)
    stamp = "%Y%m%d"
    trades: list[tuple[date, dict[str, str]]] = []
    moves: list[tuple[date, dict[str, str]]] = []
    flows: list[tuple[date, str, D]] = []  # what each row does to a currency's cash
    owned = Units(book)
    number = 7000000

    def row(day: date) -> dict[str, str]:
        nonlocal number
        number += 1
        settled = (day + timedelta(days=1)).strftime(stamp)
        return {
            "tradeDate": day.strftime(stamp), "reportDate": day.strftime(stamp),
            "settleDateTarget": settled, "dateTime": f"{day:%Y%m%d};101500",
            "transactionType": "ExchTrade", "taxes": "0", "transactionID": str(number),
            "levelOfDetail": "EXECUTION",
        }  # fmt: skip

    def sent(day: date, kind: str, currency: str, amount: D, text: str) -> None:
        nonlocal number
        number += 1
        moves.append((day, {
            "type": kind, "currency": currency, "amount": str(amount), "description": text,
            "dateTime": day.strftime(stamp), "reportDate": day.strftime(stamp),
            "settleDate": day.strftime(stamp), "transactionID": str(number),
            "levelOfDetail": "DETAIL",
        }))  # fmt: skip
        flows.append((day, currency, amount))

    def cash(currency: str, day: date) -> D:
        """The cash at the end of the day before `day`."""
        return total(a for d, c, a in flows if c == currency and d < day)

    for n, month in clock.months(14, last):
        quarter = (n - 14) % 3 == 0
        if quarter and (day := clock.in_month(month, 3, last)) is not None:
            amount = D(40000) if n == 14 else D(12000)
            text = "CASH RECEIPTS / ELECTRONIC FUND TRANSFERS"
            sent(day, "Deposits/Withdrawals", "ILS", amount, text)
        if quarter and (day := clock.in_month(month, 10, last)) is not None:
            rate, shekels = book.rate("USD", day), cash("ILS", day)
            dollars = (shekels / rate).quantize(D(1), ROUND_DOWN)
            paid = cents(dollars * rate)
            trades.append((day, {
                **row(day), "assetCategory": "CASH", "symbol": "USD.ILS",
                "description": "USD.ILS", "currency": "ILS", "buySell": "BUY",
                "quantity": str(dollars), "tradePrice": str(rate), "proceeds": str(-paid),
                "netCash": "0", "ibCommission": "-2", "ibCommissionCurrency": "USD",
            }))  # fmt: skip
            flows += [(day, "ILS", -paid), (day, "USD", dollars - 2)]
        if quarter and (day := clock.in_month(month, 17, last)) is not None:
            fund = catalog.BND if (n - 14) % 12 == 9 else catalog.VT
            price = book.price(fund, day)
            quantity = units(cash("USD", day) - 60, price)
            proceeds, fee = cents(quantity * price), D("1.70")
            trades.append((day, {
                **row(day), "assetCategory": "STK", "subCategory": "ETF", "symbol": fund.symbol,
                "isin": fund.key, "description": fund.name, "currency": "USD",
                "listingExchange": "ARCA", "buySell": "BUY", "quantity": str(quantity),
                "tradePrice": str(price), "proceeds": str(-proceeds),
                "netCash": str(-proceeds - fee), "ibCommission": str(-fee),
                "ibCommissionCurrency": "USD",
            }))  # fmt: skip
            flows.append((day, "USD", -proceeds - fee))
            owned.add(fund, day, quantity, proceeds)
        if (n - 14) % 6 == 4 and (day := clock.in_month(month, 5, last)) is not None:
            sent(day, "Broker Interest Received", "USD", D("2.35"), "USD CREDIT INT")

    for b in owned.bonuses(last):
        trades.append((b.day, {
            **row(b.day), "assetCategory": "STK", "subCategory": "ETF",
            "symbol": b.holding.symbol, "isin": b.holding.key, "description": b.holding.name,
            "currency": "USD", "listingExchange": "ARCA", "buySell": "BUY",
            "quantity": str(b.quantity), "tradePrice": "0", "proceeds": "0", "netCash": "0",
            "ibCommission": "0", "ibCommissionCurrency": "USD",
        }))  # fmt: skip
    trades.sort(key=lambda t: t[0])

    for start, end in windows(opened, last, 12):
        after = end + timedelta(days=1)
        positions = []
        for fund in (catalog.VT, catalog.BND):
            quantity = owned.on(fund, end)
            if quantity:
                price = book.price(fund, end)
                positions.append({
                    "assetCategory": "STK", "subCategory": "ETF", "symbol": fund.symbol,
                    "isin": fund.key, "description": fund.name, "currency": "USD",
                    "listingExchange": "ARCA", "position": str(quantity),
                    "markPrice": str(price), "positionValue": str(cents(quantity * price)),
                    "side": "Long", "reportDate": end.strftime(stamp),
                    "levelOfDetail": "SUMMARY",
                })  # fmt: skip
        report = [
            {"currency": c, "levelOfDetail": "Currency", "startingCash": str(cash(c, start)),
             "endingCash": str(cash(c, after))}
            for c in ("ILS", "USD")
        ]  # fmt: skip
        data = feeds.ibkr_flex_xml(
            [t for day, t in trades if start <= day <= end],
            [m for day, m in moves if start <= day <= end],
            positions,
            report,
            account=IBKR_ACCOUNT,
            opened=opened.strftime(stamp),
            period=(start.strftime(stamp), end.strftime(stamp)),
            generated=f"{after:%Y%m%d};080000",
            owner="Demo",
            ils_usd=str((1 / book.rate("USD", end)).quantize(D("0.00001"))),
        )
        demo.files.append(DemoFile(f"ibkr-flex-{start}-{end}.xml", data, "dollars"))


def coins(demo: Demo, clock: Clock, book: Book) -> None:
    """Kraken, from the second year: dollars sent and coins bought each month, kept in the earn
    wallet, with a reward a month; one ledger up to today."""
    demo.accounts.append(DemoAccount("coins", "ארנק קריפטו"))
    opened = add_months(clock.start, 20)
    rows: list[tuple[str, ...]] = []
    balance: dict[tuple[str, str], D] = defaultdict(D)
    main, earn = "spot / main", "earn / liquid"
    refs = 0

    def ref() -> str:
        nonlocal refs
        refs += 1
        return f"DEMOREF{refs:05d}"

    def add(when: str, group: str, kind: tuple[str, str], asset: str, wallet: str, amount: D,
            fee: D = D(0)) -> None:  # fmt: skip
        balance[asset, wallet] += amount - fee
        rows.append((f"DEMOTX{len(rows):06d}", group, when, *kind, asset, wallet, f"{amount:f}",
                     f"{fee:f}", f"{balance[asset, wallet]:f}"))  # fmt: skip

    for n, month in clock.months(20):
        if (day := clock.in_month(month, 8)) is not None:
            add(f"{day} 09:00:00", ref(), ("deposit", ""), "USD.HOLD", main, D(300), D("1.50"))
        if (day := clock.in_month(month, 9)) is not None:
            coin, asset = (catalog.ETH, "XETH") if n % 3 == 2 else (catalog.BTC, "XXBT")
            spent = D(290)
            got = (spent / book.price(coin, day)).quantize(D("1E-10"), ROUND_DOWN)
            buy, move = ref(), ref()
            add(f"{day} 11:00:00", buy, ("spend", ""), "USD.HOLD", main, -spent, D("2.90"))
            add(f"{day} 11:00:00", buy, ("receive", ""), asset, main, got)
            moved = ("earn", "autoallocation")
            add(f"{day} 12:00:00", move, moved, asset, main, -got)
            add(f"{day} 12:00:00", move, moved, asset, earn, got)
        if (day := clock.in_month(month, 23)) is not None:
            for asset in ("XXBT", "XETH"):
                if held := balance[asset, earn]:
                    reward = (held * D("0.0004")).quantize(D("1E-10"), ROUND_DOWN)
                    add(f"{day} 06:00:00", ref(), ("earn", "reward"), asset, earn, reward)
    member = f"kraken-spot-ledgers-{opened}-{clock.today}.csv"
    demo.files.append(
        DemoFile(f"kraken-ledgers-{clock.today}.zip", feeds.kraken_zip(rows, member), "coins")
    )
