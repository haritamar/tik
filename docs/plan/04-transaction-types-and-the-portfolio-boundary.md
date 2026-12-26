## Transaction types and the portfolio boundary

An external flow is money crossing the boundary between the investor and the account. Only external flows, plus opening and closing values, go into XIRR. What counts as external depends on the account's `cash_model`.

- **inside:** cash lives inside the account (Excellence, Spark, Kraken, a pension fund). External = cash deposits and withdrawals, a pension's insurance premiums, security transfers in or out. Buys, sells, fees and dividends are internal.
- **outside:** cash lives in the linked checking account (Otsar). External = buys, sells, dividends and interest paid to checking, custody fees, security transfers.
- **A property (#28)** is `inside`, with an exception row by row: its cash is what a property manager holds for the owner, and rent or a cost that went straight to or from the owner (`outside_cash`) is external by itself. Money the owner puts into the property or sends the manager, and what the manager pays out, are external as deposits and withdrawals are; rent and costs in the manager's hands are internal.
- **Income tax on a property's rent (#465)** is TAX, and its refund TAX\_REFUND: external when the owner paid or received it, internal in the manager's cash, as rent and costs are. Municipal or county tax on the property itself is a running cost (FEE\_OTHER), never this.
- **A mortgage payment (#30)** is the owner's money put into the property, so it is external, like any deposit. It never passes through the cash a manager holds: when the manager pays it from the rent, the payout to the owner and the payment are both entered, and come to nothing together. What the loan itself pays is never the owner's money: the part of the price it paid isn't in, and money borrowed later and paid to the owner is out.
- **A payment of the price (#397)** that the owner made is money put in on its day, like a deposit; one the mortgage paid is the loan's money and no flow (Transactions shows it as not external). Until a statement of the loan is in, it counts as the owner's, as the whole property then counts as if it had no loan. A property that no longer starts from a purchase has no price to pay: a file's payments then count in nothing.

| type | Example raw action | inside | outside |
| --- | --- | --- | --- |
| BUY | `קניה רצף`, `ק/רצף`, `קניה מחוץ לבורסה` | internal | external (money into portfolio) |
| SELL | `מכירה מחוץ לבורסה` | internal | external (money out, net of tax and fees) |
| CASH\_DEPOSIT | `העברה מזומן בשח` (positive), `העברה`, Kraken deposit | external | n/a |
| CASH\_WITHDRAWAL | `העברה מזומן בשח` (negative) | external | n/a |
| SECURITY\_TRANSFER\_IN / OUT | `העברה חיצונית מח-ן` | external, at market value | external, at market value |
| DIVIDEND | `דיבידנד` | internal | external |
| INTEREST | interest on a cash-sweep deposit | internal | external |
| STAKING\_REWARD | Kraken earn | internal | n/a |
| FEE\_MGMT | Spark monthly management fee | internal | external |
| FEE\_ACCOUNT | account handling fee | internal | external |
| FEE\_CUSTODY | `דמי נהול פקדון ניע` | internal | external |
| FEE\_OTHER | one-off transfer fee | internal | external |
| TAX / TAX\_REFUND | tax withheld as its own row; income tax on a property's rent | internal | external |
| CRYPTO\_BUY | Kraken spend + receive (paired by refid) | internal | n/a |
| INTERNAL\_TRANSFER | Kraken `earn`/`autoallocation` (spot ↔ earn wallet, paired by refid, nets to zero); Otsar `אחוד/פצול הון נותן`/`מקבל` (units of one security out, another's in, no money: no flow of market value for the account or the portfolio, but one per leg under a security, tag or class scope; a giver's fee amount is a flow for an outside-cash account, like a transfer's fee) | internal | internal, except the fee |
| FX\_CONVERSION | Excellence `קניה` on a currency instrument: two legs (shekels out, currency in), linked by group\_ref | internal | internal |
| FUND\_RETURN | a pension fund's credited gains, and its actuarial adjustment (Phoenix) | internal | n/a |
| INSURANCE | a pension's insurance premium (disability, survivors): money leaving to buy cover, like a withdrawal | external | n/a |
| UNKNOWN | any unmapped action | blocks import until mapped | blocks import until mapped |

**XIRR sign convention:** the investor's point of view. Money from the investor into the portfolio is negative. Money back to the portfolio is positive. Closing value is positive at the end date. Opening value (see anchoring) is negative at the start date.

For a BUY in an outside account, the flow is the amount actually paid, commission included (the `תמורה` column in Otsar). For a SELL, it is what was received after tax and fees. This puts costs into net returns with no special handling.

**Flow formulas from stored fields** (`amount_ccy` is the net effect on the account's cash, or on checking for outside; see Parsers):

- **outside**, every external type: flow = `amount_ccy` (checking's point of view: money into the portfolio is negative, as XIRR wants).
- **inside**, CASH\_DEPOSIT, CASH\_WITHDRAWAL and INSURANCE: flow = −(`amount_ccy` + `commission`). A deposit's `amount_ccy` is what reached the account after its fee, so the investor paid `amount_ccy + commission`; a withdrawal's portfolio receives |`amount_ccy`| − `commission`. Using `amount_ccy` alone would understate contributions and overstate returns.
- **Security transfers:** flow = ± market value of the units on the transfer date. For outside accounts, add the fee in `amount_ccy`, which is paid from checking; for inside accounts the fee comes out of the account's own cash and is internal, so it is not added.
