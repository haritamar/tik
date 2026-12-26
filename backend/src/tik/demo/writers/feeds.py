"""Reports and data files that aren't spreadsheets or PDFs: Kraken's ledger export (a CSV in a
zip), an Interactive Brokers Activity Flex report (XML), a fund's price history from Maya
and a bond's from TASE's site (CSV). See `sheets.py` for what these writers are for.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal as D

from tik.demo.writers.sheets import FIXED_TIME

KRAKEN_HEADER = [
    "txid",
    "refid",
    "time",
    "type",
    "subtype",
    "aclass",
    "subclass",
    "asset",
    "wallet",
    "amount",
    "fee",
    "balance",
    "amountusd",
    "feeusd",
    "balanceusd",
    "feecurrency",
]


def kraken_csv(rows: Sequence[tuple[str, ...]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(KRAKEN_HEADER)
    for txid, ref, time, typ, sub, asset, wallet, amount, fee, bal in rows:
        aclass, subclass = ("currency", "hold") if asset == "USD.HOLD" else ("currency", "crypto")
        writer.writerow([txid, ref, time, typ, sub, aclass, subclass, asset, wallet, amount, fee,
                         bal, "0", "0", "0", asset])  # fmt: skip
    return out.getvalue()


def kraken_zip(rows: Sequence[tuple[str, ...]], member: str) -> bytes:
    """The ledger export. A row is (txid, refid, UTC time, type, subtype, asset, wallet, amount,
    fee, balance); `member`, the file's name in the zip, holds the period."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        info = zipfile.ZipInfo(member, FIXED_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(info, kraken_csv(rows))
    return out.getvalue()


def _xml_rows(tag: str, rows: Sequence[Mapping[str, str]], account: str) -> str:
    def attr(v: str) -> str:
        return v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")

    return "".join(
        f'<{tag} accountId="{account}" '
        + " ".join(f'{k}="{attr(v)}"' for k, v in row.items())
        + " />\n"
        for row in rows
    )


IBKR_EMPTY_SECTIONS = "<Transfers />\n<CorporateActions />\n"


def ibkr_flex_xml(
    trades: Sequence[Mapping[str, str]],
    cash: Sequence[Mapping[str, str]],
    positions: Sequence[Mapping[str, str]],
    cash_report: Sequence[Mapping[str, str]],
    *,
    account: str,
    opened: str,
    period: tuple[str, str],
    generated: str,
    owner: str,
    ils_usd: str,
    extra: str = IBKR_EMPTY_SECTIONS,
) -> bytes:
    """An Activity Flex Query report: each row is its element's attributes. Dates are YYYYMMDD;
    `ils_usd` is the dollars per shekel on the period's last day."""
    sections = (
        f'<AccountInformation accountId="{account}" currency="USD" '
        f'accountType="Individual" name="{owner}" dateOpened="{opened}" />\n'
        f"<CashReport>\n{_xml_rows('CashReportCurrency', cash_report, account)}</CashReport>\n"
        f"<OpenPositions>\n{_xml_rows('OpenPosition', positions, account)}</OpenPositions>\n"
        f"<Trades>\n{_xml_rows('Trade', trades, account)}</Trades>\n"
        "<TransactionTaxes />\n"
        f"<CashTransactions>\n{_xml_rows('CashTransaction', cash, account)}</CashTransactions>\n"
        "<InterestAccruals />\n"
        + extra
        + f'<ConversionRates>\n<ConversionRate reportDate="{period[1]}" fromCurrency="ILS" '
        f'toCurrency="USD" rate="{ils_usd}" />\n</ConversionRates>\n'
    )
    return (
        '<FlexQueryResponse queryName="tik" type="AF">\n<FlexStatements count="1">\n'
        f'<FlexStatement accountId="{account}" fromDate="{period[0]}" '
        f'toDate="{period[1]}" period="Last365CalendarDays" whenGenerated="{generated}">\n'
        f"{sections}</FlexStatement>\n</FlexStatements>\n</FlexQueryResponse>\n"
    ).encode()


MAYA_HEADER = (
    "מס' קרן,תאריך,מחיר קניה,מחיר פדיון,דמי ניהול (%),שווי נכסים במיל' ₪,"
    "דמי נאמנות (%),שיעור הוספה (%)"
)


def maya_prices_csv(
    fund: str,
    prices: Mapping[date, D],
    header: str = MAYA_HEADER,
) -> bytes:
    """A fund's price history as downloaded from Maya (TASE's disclosure site): UTF-8 with a BOM,
    CRLF, one fund per file, newest day first, the fund number zero-padded to 8 digits, dates
    DD.MM.YYYY, prices in agorot (buy equal to redemption), and columns tik ignores."""
    lines = [header]
    for day in sorted(prices, reverse=True):
        p = f"{prices[day]:.2f}"
        lines.append(f"{fund.zfill(8)},{day:%d.%m.%Y},{p},{p},0.25,123.4,0.05,0")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8-sig")


TASE_HISTORY_HEADER = (
    "תאריך,שער נעילה מתואם,סוג שער מתואם,שער נעילה (באגורות),שינוי (%),שער פתיחה,שער בסיס,שער גבוה,"
    'שער נמוך,הון רשום למסחר,שווי שוק (אלפי ש"ח),מחזור המסחר (₪),מחזור ביחידות ,מספר עסקאות,'
    "סוג האקס,מקדם אקס,ממ\"מ,אחוז החזקות הציבור למדד,מועד עדכון ממ''מ אחרון"
)


def tase_history_csv(
    name: str,
    prices: Mapping[date, D],
    header: str = TASE_HISTORY_HEADER,
    adjusted: D = D("0.97"),
) -> bytes:
    """A bond's end-of-day history as downloaded from its page on TASE's site: UTF-8 with a BOM,
    CRLF, a title with the name (and no number), the range of dates, the header, then newest day
    first, dates DD/MM/YYYY and prices in agorot with 4 decimals. The adjusted close (here the raw
    one times `adjusted`) is the raw one less what was paid since."""
    first, last = min(prices), max(prices)
    lines = [
        f"נתונים היסטוריים - סוף יום {name}",
        f"מתאריך {first:%d/%m/%Y}  עד תאריך {last:%d/%m/%Y}",
        header,
    ]
    for day in sorted(prices, reverse=True):
        p = f"{prices[day]:.4f}"
        lines.append(
            f"{day:%d/%m/%Y},{prices[day] * adjusted:.4f},שער נעילה,{p},0.01,{p},{p},{p},{p},"
            "1000000,1000,25000,24500,12,,,,,"
        )
    return ("\r\n".join(lines) + "\r\n").encode("utf-8-sig")
