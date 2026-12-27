# tik

tik shows the value and returns of your investments from the official reports your brokers, banks
and pension funds give you. You download the reports, drop them into tik, and it checks them against
each other and tells you what is missing. It runs on your own computer, and your
reports and numbers stay there.

What it shows:

- Value and returns per account and per group, as money-weighted (XIRR) and time-weighted returns,
  nominal and after inflation. Retirement savings (pension, provident and insurance accounts) are
  kept apart from liquid investments, with a total for each and for both.
- Costs and fees, per year and by type, including estimated fund fees where tik has a figure.
- Allocation by asset class, currency, account, region, style and manager, where the data allows.
- What is missing or doubtful in the data (a report that should have arrived, a gap before an
  account's first report, a transfer only one side reported), with a question to answer or a file
  to add.
- Hebrew (right to left, the default) and English, light and dark themes.

The screenshots below use invented data.

![Home: net worth, return, data freshness and wealth over time](docs/images/home.png)

![Returns per year, nominal and real](docs/images/returns.png)

![Costs per year and what could not be counted](docs/images/costs.png)

![Data: questions tik asks and what is missing](docs/images/data.png)

## What it reads

tik reads files you download yourself; it never asks for your bank or broker password. It recognises a file by its
content, not its name. Importing the same file twice changes nothing, and every import shows what
would change and asks before writing.

| Source | Reports to download |
| --- | --- |
| Otsar Ha-Hayal (bank securities account) | The transactions export ("תנועות בני"ע - אקסל מורחב", `.xls`) and the holdings report ("תיק ני"ע", `.xlsx`; the older monthly "תיק לתאריך" statement also works) |
| Excellence | The transactions export ("תנועות היסטוריות") and the holdings report ("תיק סוף יום", or "יתרות מקוונות"), `.xlsx` |
| Spark (provident and study funds) | The transactions and holdings exports, `.xlsx` |
| Phoenix pension funds | The yearly and quarterly reports and the current-balance page of the fund's website, PDFs |
| Phoenix managers' insurance | The detailed yearly report of the policy, PDF |
| Clal pension funds | The yearly and quarterly reports, PDFs |
| Clal managers' insurance | The detailed yearly report of the policy, PDF |
| Kraken | The ledgers export (a `.zip` with a CSV), or the full ledger fetched through Kraken's API with a read-only key |
| Interactive Brokers | An Activity Flex Query report (`.xml`), or fetched through the Flex Web Service with a read-only token |

History that no report covers (before an account's reports start, or an account with no reports at
all) can be entered by hand in a CSV file (`tik manual-template` writes an example). It goes
through the same preview and checks, and every number that depends on it says so.

Files beyond the reports only improve the numbers and are never required: price histories of Israeli
mutual funds downloaded by hand from Maya and of
bonds from the Tel Aviv Stock Exchange's site, and the Capital Market Authority's public pension and
provident track files. The Data page suggests them where they would help.

## Install and first use

You need [git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/) (it fetches the right Python
by itself) and Node.js: 22 from 22.22.2, 24 from 24.15, or 26 and up. tik is developed on macOS;
Linux should work, Windows is untested.

```sh
git clone https://github.com/haritamar/tik.git
cd tik
(cd backend && uv sync)                    # Python dependencies
(cd frontend && npm ci && npm run build)   # the web interface
cd backend
uv run tik serve                           # opens http://127.0.0.1:8000 in your browser
```

Then, in the browser:

1. Open the Data page. With no portfolio yet it asks for a name ("Start a portfolio"); type one and
   press "Create the portfolio".
2. Drop your report files on the Data page, or choose them. tik shows what each file would add and
   asks you to confirm; it also asks about anything it cannot tell by itself, such as the kind of
   account. Add the reports of each account, with its holdings report where there is one. For
   Kraken and Interactive Brokers, "Connect" can fetch the history through their API instead, once
   their read-only keys are set (see Privacy).
3. Press "Refresh market data" on the Data page to fetch prices, exchange rates and inflation
   (see Privacy below). tik also does this when it starts, at most once a day.
4. Look at Home, Returns, Allocation and Costs, and answer the questions on Data.

Stop the server with Ctrl+C. Start it again with `uv run tik serve` from the `backend` folder.

There is also a command line for the same actions: `uv run tik --help` lists it
(`uv run tik import FILES --portfolio NAME`, `uv run tik report --portfolio NAME` and more).

**Updating.** Stop tik and copy the `data` folder first: an update can change the database, tik makes
no backup of its own before that, and an older version may not read it. Then, in the `tik` folder:
`git pull`, then `(cd backend && uv sync)` and
`(cd frontend && npm ci && npm run build)`, then start it again. The database upgrades itself when
tik starts.

**Where the data lives.** In the `data` folder of the checkout (set `TIK_DATA_DIR` to use another
place): `tik.db` (the database), `raw/` (the report files you imported, kept so tik can read them
again) and `backups/` (copies of the database tik makes before an import or another change that is
hard to undo). These are on the same disk, so to back up, copy the whole `data` folder to another
place while tik is stopped. The folder holds your account numbers and balances: keep the copy private.

The library tik uses to read Yahoo Finance also keeps a small cache in your system's cache folder
(on macOS `~/Library/Caches/py-yfinance`): the tickers it looked up and Yahoo's cookies, no amounts.

## Privacy

Your reports, the database and everything derived from them stay on your computer. tik has no
account, no analytics and no server of its own.

By itself, tik sends requests for public market data, and looks up the address of a property you
add (below). Market data is fetched when tik starts
(at most once a day, unless `TIK_AUTO_REFRESH=0` is set), when you press "Refresh market data" and with
`uv run tik refresh-market-data`. These requests go to:

- **Yahoo Finance**: prices, splits, exchange rates, fund fees and asset mix of the securities you
  hold. A request carries the security's ticker (and, for a foreign security with no known ticker,
  its ISIN) and a date range, which can start at your first transaction in it. Yahoo also sets
  cookies, as it does in a browser.
- **Funder** (funder.co.il): the number of each Israeli mutual fund and bond you hold, to read its price.
- **Bank of Israel** (edge.boi.gov.il), for exchange rates: the currencies you hold and a date range
  that starts shortly before your earliest transaction or property value.
- **Central Bureau of Statistics** (api.cbs.gov.il), for the consumer price index, which says nothing
  about you. Only if you add a property that follows an Israeli house-price index, also for that
  index: the national one and, if the property uses it, its district's (Jerusalem, North, Haifa,
  Center, Tel Aviv or South). So it can see that you have a property in Israel and in which of these
  districts, never the town or address.
- **Federal Housing Finance Agency** (fhfa.gov), only if you add a property that follows an American
  house-price index: one file with every metropolitan area. So it can see that someone uses its
  index, not which area.

So these sites can see your computer's address, and between them which securities and currencies you
hold and from about when, and roughly where a property is (its Israeli district, or that it is in the
United States); never your name, account numbers, balances or amounts, or what a property is worth.

If you enter a property's street and city, tik looks the address up once after you save it, to show
it on a map: at OpenStreetMap (nominatim.openstreetmap.org) for Israel, or at the US Census Bureau
(geocoding.geo.census.gov). While the Real estate page shows that map, your browser loads its
pictures from OpenStreetMap (tile.openstreetmap.org). So these services can see your computer's
address and where the property is; never whose it is, its name in tik or what it is worth. To keep
addresses to yourself, leave the street empty, or set `TIK_ADDRESS_LOOKUP=0`, which turns the lookup
off (a map you already have stays).

If you set up fetching from Kraken or Interactive Brokers (their read-only credentials, in the
environment or in a `.env` file in the checkout, never committed), tik also contacts that broker
when you ask it to fetch. Kraken receives the API key and a signature made with the private key,
never the private key itself; Interactive Brokers receives the Flex token and the query id.

Links in the app, for example to a fund's page on Maya, the Tel Aviv Stock Exchange or Yahoo
Finance, open in your browser only when you click them, and their address can name the security.
The web interface itself comes from your own computer, with its font included; only a property's map
is loaded from elsewhere.

## Market data

Prices and other market data come from third-party sites (Yahoo Finance, Funder, the Bank of Israel,
the Central Bureau of Statistics, the Federal Housing Finance Agency), each with its own terms.
Funder's terms restrict automated collection. Whoever runs tik is responsible for complying with
those terms; if you are not sure that you may, turn the automatic refresh off (`TIK_AUTO_REFRESH=0`)
and enter prices by hand or from files. tik also ships lists of Israeli securities and funds
compiled from public Tel Aviv Stock Exchange and Maya listings; their own terms apply to that data.

## Disclaimer

tik is not financial, investment or tax advice. Its numbers may be wrong: a report may be read
wrongly, data may be missing, prices and inflation figures may be estimated. Check them against your
broker's own reports before relying on them. tik is not affiliated with, endorsed by or connected to
any bank, broker, pension fund, insurer or data provider it names. It is provided as is, without
warranty of any kind (see [LICENSE](LICENSE)).

## Status of the project

tik is a personal project, shared as is. It is not taking issues or contributions for now (see
[CONTRIBUTING.md](CONTRIBUTING.md); security reports: [SECURITY.md](SECURITY.md)). Forks are welcome
under the licence. The author may later change the licence for new versions, or close the project.
It is licensed under the [Apache License 2.0](LICENSE); bundled third-party material is listed in
[THIRD_PARTY.md](THIRD_PARTY.md).

## For developers

- [`AGENTS.md`](AGENTS.md) has the conventions, the commands and the rules for working in the
  repository (AI coding agents read it too); [`docs/PLAN.md`](docs/PLAN.md) indexes the design.
- `just test` runs the lint, type checks and unit tests of both sides, `just e2e` the browser tests
  and `just dev` the backend and a hot-reloading frontend (needs [just](https://github.com/casey/just)
  and [pre-commit](https://pre-commit.com/); `just setup` installs everything).
- Tests use only invented reports (`backend/tests/synthetic/`); never commit real reports.
- Running tik on a server is not documented yet. The local mode, which `tik serve` runs, has no
  sign-in: it must not be exposed to a network, and it refuses to listen on one unless told to
  (`TIK_ALLOW_NETWORK`, in `backend/src/tik/config.py`).
