## Demo portfolio

A portfolio of invented data that can be shown to anyone, with meaningful numbers on every page (#46). `tik demo build` makes it (`backend/src/tik/demo/`): it writes an invented saver's broker reports, about five years of them ending today, and imports them through the real import pipeline, as a user would. Nothing is written to the database as rows directly, so the demo also shows what tik really does with such files.

### What it holds

| Account | Files | What it shows |
| --- | --- | --- |
| Otsar Ha-Hayal | A manual history file, yearly transaction exports, holdings today | Manual history, ETFs, a mutual fund, a money market fund, a share with its dividends, a bond with its interest, custody and transfer fees, a sale with tax, tax corrections both ways, transfers out |
| Excellence | Transaction exports of three months, an end-of-day report today | Deposits, purchases, units that arrived from the bank, days confirmed as quiet |
| Spark | A transaction export per calendar year, holdings | A study fund; **its last months' statements are missing on purpose** |
| Spark, twice more | A transaction export per calendar year, holdings today | A provident fund (retirement savings) and an investment provident fund, both run by the holder: a gold fund, handling fees |
| Interactive Brokers | A Flex report per year | Shekels converted to dollars, two funds listed in the US |
| Kraken | One ledger | Coins, rewards |
| Phoenix and Clal pension funds | A yearly report per year that has one, the newest quarterly one (Phoenix) | An old fund that moved into the new one and was answered as closed |
| Phoenix and Clal policies | A yearly report per year that has one | A policy that still gets deposits, and one that doesn't |
| Maya | One price file | The price history of an invented mutual fund |

- **The answers a user would give** are given: the transfer from the bank to Excellence, the money that moved between the pension funds, Excellence's quiet days, and the old pension fund being closed. Two things are left open so that Data and Data Health have something to show: units that left the bank and arrived nowhere, and Spark's missing statements.
- **Three tags**, made with the app's own code and overlapping, so Returns has its table by tag.
- **No asset class "real estate":** only a person's tag on a security gives it, and that is shared by every portfolio. The coverage test names it with that reason.
- **Real public securities, invented holdings (decided with the maintainer, 11/12/2026).** Broad index ETFs, bond and treasury-bill ETFs, Bitcoin and Ether (and since #130 a gold ETF, a money market fund and a large share), so the charts follow real markets and the normal refresh keeps their prices. Quantities, amounts, accounts and the employer are invented; only public names appear. **The foreign funds are ones listed in dollars only.** A fund that also trades in other currencies has one ISIN for all its listings, and tik keeps an ISIN on one security, so the demo would take it from a user's holding of another listing.
- **The mutual fund is invented too**, because a Maya file's prices are stored for every portfolio. Its number fails the check digit every real TASE number has, so no real holding can ever meet it. Each build replaces its stored prices whole. No catalog lists it, so tik first takes it for an ETF, the default; its Maya file makes it a mutual fund (docs/plan/09, "A security's kind").
- **The bond is invented for a like reason:** the bank's holdings report is what says a security is a bond, and a kind is shared. Its number fails the check digit too, and its price comes only from the demo's own reports, as a bond's does.

### Built, not stored

- **No migration ever carries demo rows (decided with the maintainer, 11/12/2026).** Dates are relative to the day of the build and nothing is random: every quantity follows from the day and the prices. Without stored prices two builds on the same day are identical, and with them the structure and the dates are.
- **Prices.** A trade, and each price a report prints, takes the security's stored price of that day, else a stand-in (`demo/standins.py`): a function of the security and the day alone (a trend, two slow waves and a little noise). Before the first stored price the stand-in is scaled to meet it. A stored split is booked as these brokers book one: a purchase of the bonus units at no cost on the day, and more units in the reports after it. A manual history file can't hold such a purchase, so the bank's exports then start with the month of the first split. A reverse split inside the demo's years stops the build (units would leave for nothing, which most of these layouts can't say): the demo then needs another security.
- **A stand-in is never stored**, so no real portfolio can read one. The analytics need exchange rates and the consumer price index too: for the demo only, `analytics/market.py` falls back to stand-ins for days before the first stored one (all days, when nothing is stored), and marks such a rate as estimated, as it does any other.
- **The first build comes before the prices.** tik fetches prices only for securities it knows, and it meets these in the first build. So on a new database the first demo trades at stand-in prices, and once the refresh has fetched the real ones its returns are off until the next build. The command says so, and to run `tik refresh-market-data` and build again.
- **The writers ship with tik.** `demo/writers/` writes every report layout, and the synthetic test fixtures are written with the same code (`tests/synthetic/make_synthetic.py` imports it, never the reverse). That is why openpyxl and xlwt are runtime dependencies.

### Replaced whole

- **`portfolios.is_demo` marks it** (at most one, by a partial unique index). tik finds the demo by this flag and never by its name: a user's own portfolio named "Demo" is an ordinary portfolio, the name is free for anyone, and the CLI's `--portfolio Demo` never reaches the demo.
- **A build happens aside.** The new portfolio has `hidden_since` set until it is complete, and `access.portfolios()` and `role_in()` leave a hidden portfolio out for everyone, the local user included. It is then checked: no gap between an account's transactions, and each holdings report exactly what they leave. One short transaction replaces the mutual fund's shared prices, hides the old demo and shows the new one, and then the old one is deleted.
- **One build at a time**: an advisory lock on Postgres, a locked file in the data directory on SQLite. A second one says so and changes nothing, and so does one while tik is rebuilding from its files.
- **When the lock is lost** (on Postgres, where it lasts as long as the connection that took it, and a host may close that one), another build can start. So a build checks that it still holds the lock before each file and just before the new demo takes the old one's place. One that lost it stops with an error that says so and deletes what it made, and the old demo stays. Once the new demo is in place the build is done, and a lock lost after that is no error.
- **A build that fails**, or is stopped with Ctrl-C, deletes what it made, and the old demo stays, with the fund's prices as they were. If the process is killed, what it left is hidden, and the next build deletes it: with one build at a time, a hidden portfolio is never another build's. No raw file is left either way: a note of each file is committed before the file is stored, and goes in the commit that gives the file its own row. A build that lost its lock may find its portfolio deleted by another one, with its notes, before the file was stored; so a build that finds its portfolio gone deletes each of its files by name, unless something else needs the same bytes. Only there, and in the last look that every deletion takes at its files (below), can a file of invented data stay: when the process is killed, or the store doesn't answer, before that is done.
- **Deleting** (`demo/delete.py`) covers every table that points at a portfolio, directly or through an account or an import, found from the schema, so a new table needs no change there. Feedback and logged errors stay, without their link to the portfolio. The rows go first, leaving a note of each raw file (a discarded import, which nothing reads); then the files, unless another portfolio's import or price file, or an open error, needs the same bytes; then the notes and the portfolio; then it looks at each file once more. Two deletions can be at work at once, when a build that lost its lock fails, and each keeps a file that the other's portfolio names; the one that ends last finds that nothing names it any more, and deletes it. A deletion that stops before the portfolio is gone, say because the bucket doesn't answer, never stands in the way of `tik rebuild`, and the next build finishes it. `tik migrate`, which records the Maya files whose prices are stored, leaves out those that such a note names. Only the demo or a hidden portfolio can be deleted; there is no such action for a user's own.
- **No backup is taken**: a build replaces only invented rows.
- **It never stands in the way of real data**: `tik copy-db` deletes the demo of a server that holds no other portfolio and then copies (docs/plan/13, "Copying a local database to a hosted one"), so a new server can have its demo first (#127).
- **A deployment rebuilds it with `tik job demo-build`**, on its own schedule (weekly, say, and after each deploy), so its latest reports are never old. It is the same build; another build or a rebuild at work is then nothing to do (exit 0), where `tik demo build` exits 1. It has no row in `jobs`: nobody waits for it in the app. It ends by storing everyone's figures again, as a refresh does, since any write makes them stale.

### Who sees it

- **Every signed-in user may open it, read only, and nobody may change it** (decided with the maintainer, 11/12/2026; #47), an admin and the local user included (`access.role_in`, docs/plan/13-storage-backup-and-hosting-readiness.md, "Users and portfolios"). Every route that changes a portfolio answers 403 `forbidden` for it. So do the two kinds an admin may otherwise use as a viewer or with no portfolio: joining two entries of one fund, and the answers about shared securities while the demo is the portfolio shown (`NotInDemo`, `api/deps.py`). What is the user's own (their language, keys, devices, invitations, feedback, a new portfolio) works while the demo is shown.
- **It is nobody's own portfolio.** `GET /portfolios` lists it last, with `is_demo`. The switcher shows it apart from the user's portfolios, and it is shown only once it is chosen: someone with no portfolio yet sees the usual first step, with a link to the demo under it. The browser remembers the choice as "the demo" and not by its id, which every build changes.
- **A banner above every page says "Demo: invented data"**, in both languages, and can't be put away. The notes that tell a viewer to ask a manager say instead that the demo can't be changed. Settings has no Members section for it.
- **An admin's questions stay out of it.** They are about real portfolios, so in the demo neither Data nor its badge shows them.
- **Nobody is notified about it**, since notifications go to a portfolio's managers and it has none.
- **Feedback and errors sent from it say so.** Their link to the portfolio goes with the next build, so the server marks the row itself (`demo` in the feedback's `params` or the error's `context`), and `tik feedback list` prints `demo` on its line.

### Kept complete by tests

**Tests, not reminders, keep the demo complete (decided with the maintainer, 11/12/2026; #48).** A feature that comes without demo data fails one of these:

- **Tables and values** (`backend/tests/demo/test_coverage.py`). The test builds the demo offline. Every table that points at a portfolio, directly or through an account, an import or a tag, must have a row of it, and the demo must use every value of the enums that pages branch on (account kinds, portfolio groups, transaction types, institutions and others). What has none is named in a list with its reason, and an entry that isn't true any more fails too. A new enum must be put on one side or the other.
- **The delete.** The same file gives every one of those tables a row of the demo, also those it has none in, deletes the demo, and checks that none keeps a row of it.
- **Pages** (`frontend/e2e/demo.spec.ts`). Every page in the app's own list opens on the demo, in both languages, and must show the cards, charts and rows named for it, with no empty state, error or failed request. A page that isn't named fails. The test also reaches the demo as a user does: by the link shown to someone with no portfolio, and from the portfolio menu.

### It decides nothing for real portfolios

Securities and prices are shared, so the demo's reports could otherwise change what others see:

- It isn't counted among a security's holders, its reports record no claims about one, and an admin's answer can still be undone after the demo's reports found a security by it (`ingest/claims.py`, `ingest/staging.py`).
- Its trades and reports never judge a price source (`marketdata/refresh.py`), since they may be at stand-in prices. For the same reason its report prices never confirm a ticker tik found (`marketdata/found_tickers.py`).
- Its trades name a security's ticker only while no real portfolio's trades name one (`marketdata/report_tickers.py`). The demo's own securities need that to be priced, and the ticker is the real one.
- Its securities are never listed among those an admin is asked about for being without a currency.
- A refresh neither fetches nor warns about the invented fund and bond (`INVENTED` in `demo/catalog.py`, `fetched_securities` in `marketdata/refresh.py`): no source has them and the demo is read only, so a "no ticker" line about them would only hide real ones. Every other security is still asked about, one whose owner answered that it has no Yahoo ticker included.

What it leaves in the shared tables is public: the securities themselves, which the refresh then keeps priced, and the invented fund and bond, which it leaves out.
