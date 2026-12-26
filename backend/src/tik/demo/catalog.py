"""What the demo portfolio holds: real public securities, named as a bank names them, an invented
fund and an invented bond. Their prices come from the stored history where there is one
(`tik.demo.build`), else from the stand-ins; their quantities and amounts are invented
(`tik.demo.generate`).

The public ones are securities tik prices by itself, so the normal refresh keeps the demo's charts
up to date: the numbers are in the TASE catalogs and the symbols are Yahoo's. The fund is invented
because a price file's prices are stored for every portfolio, and the bond for that and because a
report that says a security is a bond says it for every portfolio: their numbers fail the check
digit that every TASE number has, so they can't be anyone's.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from tik.demo.standins import Shape, level, rounded


@dataclass(frozen=True)
class Holding:
    key: str  # the TASE number, the ISIN, or a coin's symbol
    name: str
    shape: Shape  # its stand-in price: agorot for a TASE number, else dollars
    symbol: str = ""

    @property
    def tase(self) -> bool:
        return self.key.isdigit()

    def standin(self, day: date) -> Decimal:
        return rounded(level(self.key, self.shape, day), "0.1" if self.tase else "0.01")


SP500 = Holding("1159250", "iShares Core S&P 500 UCITS ETF", Shape(229000, 0.10, 0.06, 0.008))
WORLD = Holding("1159235", "iShares MSCI ACWI UCITS ETF", Shape(32500, 0.10, 0.06, 0.008))
EMERGING = Holding("1159169", "iShares Core MSCI EM IMI UCITS ETF", Shape(12400, 0.05, 0.08, 0.009))
EUROPE = Holding("1159094", "iShares Core MSCI Europe UCITS ETF", Shape(31000, 0.06, 0.06, 0.007))
TA125 = Holding("1146356", 'קסם ETF ת"א 125', Shape(24000, 0.16, 0.08, 0.009))
BONDS = Holding("1146158", "קסם ETF תל גוב צמודות 2-5", Shape(2840, 0.025, 0.01, 0.001))
TBILLS = Holding("1146273", 'קסם ETF מק"מ', Shape(3010, 0.03, 0.001, 0.0001))
GOLD = Holding(
    "1146422", 'קסם ETF (4A) LBMA Gold Price PM מנוטרלת מט"ח', Shape(17000, 0.14, 0.08, 0.007)
)
SHARE = Holding("230011", "בזק", Shape(520, 0.08, 0.10, 0.012))  # it pays dividends
# A money market fund, in TASE's fund list since the end of 2022: never traded before that.
CASH_FUND = Holding("5136544", "מיטב (00) כספית שקלית כשרה", Shape(1090, 0.04, 0.001, 0.0001))
FUND = Holding("5199991", "קרן לדוגמה אג״ח ומניות", Shape(14000, 0.055, 0.02, 0.002))
BOND = Holding("1199990", "אג״ח ממשלתי לדוגמה", Shape(98, 0.008, 0.015, 0.001))
INVENTED = (FUND, BOND)  # no source has their prices: a refresh leaves them out

# Listed in dollars only. A fund that trades in several currencies shares one ISIN between its
# listings, and tik keeps an ISIN on one security: the demo would take it from a real holding.
VT = Holding(
    "US9220427424", "VANGUARD TOT WORLD STK ETF", Shape(117.5, 0.12, 0.06, 0.008), symbol="VT"
)
BND = Holding(
    "US9219378356", "VANGUARD TOTAL BOND MARKET", Shape(72, 0.01, 0.02, 0.002), symbol="BND"
)

BTC = Holding("BTC", "BTC", Shape(94000, 0.25, 0.22, 0.02))
ETH = Holding("ETH", "ETH", Shape(3300, 0.10, 0.28, 0.025))

HOLDINGS = (
    SP500, WORLD, EMERGING, EUROPE, TA125, BONDS, TBILLS, GOLD, SHARE, CASH_FUND, *INVENTED,
    VT, BND, BTC, ETH,
)  # fmt: skip


def check_digit_holds(number: str) -> bool:
    """Whether a TASE number's last digit is its check digit (Luhn), as every real one's is."""
    total = 0
    for i, digit in enumerate(reversed(number)):
        n = int(digit) * (1 + i % 2)
        total += n - 9 if n > 9 else n
    return total % 10 == 0
