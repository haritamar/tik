## Demo portfolio

A portfolio of invented data that can be shown to anyone, with meaningful numbers on every page (#46). `tik demo build` makes it (`backend/src/tik/demo/`): it writes an invented saver's broker reports, about five years of them ending today, and imports them through the real import pipeline, as a user would. Nothing is written to the database as rows directly, so the demo also shows what tik really does with such files.

### What it holds

| Account | Files | What it shows |
| --- | --- | --- |
| Otsar Ha-Hayal | A manual history file, yearly transaction exports, holdings today | Manual history, ETFs, a mutual fund, custody fees, a sale with tax, transfers out |
| Excellence | Transaction exports of three months, an end-of-day report today | Deposits, purchases, units that arrived from the bank, days confirmed as quiet |
| Spark | A transaction export per calendar year, holdings | A study fund in the retirement group; **its last months' statements are missing on purpose** |
| Interactive Brokers | A Flex report per year | Shekels converted to dollars, two funds listed abroad |
| Kraken | One ledger | Coins, rewards |
| Phoenix and Clal pension funds | A yearly report per year that has one, the newest quarterly one (Phoenix) | An old fund that moved into the new one and was answered as closed |
| Phoenix and Clal policies | A yearly report per year that has one | A policy that still gets deposits, and one that doesn't |
| Maya | One price file | The price history of an invented mutual fund |

- **The answers a user would give** are given: the transfer from the bank to Excellence, the money that moved between the pension funds, Excellence's quiet days, and the old pension fund being closed. Two things are left open so that Data and Data Health have something to show: units that left the bank and arrived nowhere, and Spark's missing statements.
- **Real public securities, invented holdings (decided with the maintainer, 11/12/2026).** Broad index ETFs, bond and treasury-bill ETFs, Bitcoin and Ether, so the charts follow real markets and the normal refresh keeps their prices. Quantities, amounts, accounts and the employer are invented; only public names appear.
- **The mutual fund is invented too**, because a Maya file's prices are stored for every portfolio. Its number fails the check digit every real TASE number has, so no real holding can ever meet it. Each build replaces its stored prices whole.

### Built, not stored

- **No migration ever carries demo rows (decided with the maintainer, 11/12/2026).** Dates are relative to the day of the build and nothing is random: every quantity follows from the day and the prices. Without stored prices two builds on the same day are identical, and with them the structure and the dates are.
- **Prices.** A trade, and each price a report prints, takes the security's stored price of that day, else a stand-in (`demo/standins.py`): a function of the security and the day alone (a trend, two slow waves and a little noise). Before the first stored price the stand-in is scaled to meet it. Splits that are stored change the units the later reports show, as they would in real ones.
- **A stand-in is never stored**, so no real portfolio can read one. The analytics need exchange rates and the consumer price index too: for the demo only, `analytics/market.py` falls back to stand-ins for days before the first stored one (all days, when nothing is stored), and marks such a rate as estimated, as it does any other.
- **The first build comes before the prices.** tik fetches prices only for securities it knows, and it meets these in the first build. So on a new database the first demo trades at stand-in prices, and once the refresh has fetched the real ones its returns are off until the next build. The command says so, and to run `tik refresh-market-data` and build again.
- **The writers ship with tik.** `demo/writers/` writes every report layout, and the synthetic test fixtures are written with the same code (`tests/synthetic/make_synthetic.py` imports it, never the reverse). That is why openpyxl and xlwt are runtime dependencies.

### Replaced whole

- **`portfolios.is_demo` marks it** (at most one, by a partial unique index). tik finds the demo by this flag and never by its name: a user's own portfolio named "Demo" is an ordinary portfolio, the name is free for anyone, and the CLI's `--portfolio Demo` never reaches the demo.
- **A build happens aside.** The new portfolio has `hidden_since` set until it is complete, and `access.portfolios()` and `role_in()` leave a hidden portfolio out for everyone, the local user included. It is then checked: no gap between an account's transactions, and each holdings report exactly what they leave. One short transaction hides the old demo and shows the new one, and then the old one is deleted.
- **A build that fails**, or is stopped with Ctrl-C, deletes what it made, and the old demo stays. If the process is killed, what it left is hidden, and the next build deletes it once it is an hour old (a newer one may be another build at work).
- **Deleting** (`demo/delete.py`) covers every table that points at a portfolio, directly or through an account or an import, found from the schema, so a new table needs no change there. Feedback and logged errors stay, without their link to the portfolio. Raw files go first, unless another portfolio's import or price file, or an open error, needs the same bytes. Only the demo or a hidden portfolio can be deleted; there is no such action for a user's own.
- **No backup is taken**: a build replaces only invented rows.

### It decides nothing for real portfolios

Securities and prices are shared, so the demo's reports could otherwise change what others see:

- It isn't counted among a security's holders, and its reports record no claims about one (`ingest/claims.py`).
- Its trades and reports never judge a price source (`marketdata/refresh.py`), since they may be at stand-in prices.
- Its securities are never listed among those an admin is asked about for being without a currency.

What it leaves in the shared tables is public: the securities themselves, which the refresh then keeps priced, and the invented fund.
