---
name: find-provider-data
description: Find public data that fills a gap broker reports leave (fund fees, exposure, classification, old prices, pension and gemel track returns and asset mixes) - which file, where to download it, its quirks, and whether tik may fetch it automatically. Use when a phase needs fund or track metadata, when a security or account has no fee, exposure or class, or when adding a new provider.
---

# Find provider data

Broker reports give transactions and holdings. Fees, exposure, classification, older prices and
pension track data come from public files published by TASE and the Capital Market Authority, or by
the fund managers themselves. These files are **never required**: every page works without them, and
each one only makes a number more exact (AGENTS.md, "Extra files make numbers better"). Where one
would help, Data suggests it.

## Rules

- **Respect each site's rules.** Read its robots.txt and terms before any automated fetch. Never work
  around robots.txt, a bot filter or a CAPTCHA, not even "just once". If a site forbids or blocks
  automated access, the file is a hand download: the maintainer (or a browser they drive) downloads
  it, and tik imports the uploaded file.
- **These are public files**, not the maintainer's data. Reading their headers and structure is fine.
  Still, the files stay outside the repo (the `privacy` hook blocks `.csv`/`.xml`/`.xlsx` outside
  `backend/tests/synthetic/`); the repo keeps only what tik derives from them (a committed catalog
  like `tickers.json` or `fund_catalog.json`) or nothing at all (data imported into the DB).
- **Check the header before building.** Print column names, row counts, value shapes and encodings,
  and compare them with what the plan (`docs/plan/`) describes. If a file differs from the plan in financial
  meaning (units, percent vs amount, gross vs net), stop and ask the maintainer.
- **Same day.** Files that are compared with each other (the TASE lists, a catalog checked against
  Yahoo) are downloaded on the same day.
- **Record what you learn here**: a new source, a moved page, a changed header.

## Sources

| What | Source | Where | Automatic? | Quirks |
| --- | --- | --- | --- | --- |
| Israeli mutual funds: fees (management, trustee, distribution), exposure bands, classification, features | TASE, Maya | maya.tase.co.il/en/funds/mutual-funds, the page's **Download** button (it isn't a link; look on the page itself) | No (Maya's rules forbid it; bot protection) | Moved off market.tase.co.il, whose menu links here. One header row, UTF-8 with BOM, ~2,000 funds, 7-digit numbers. Bands as two columns (share digit 0-6, FX 0/A-F). "Yaer Yield" is TASE's typo. Distribution commission "0.35%" or "Exempt". |
| TASE ETFs: management fee, exposure profile, classification, symbol, ISIN | TASE | market.tase.co.il/en/market_data/etfs, **CSV** | Hand download (used for committed catalogs) | Title row, "As of" row, then the header (trailing spaces in "ISIN ", "Symbol "). 8-digit zero-padded numbers (tik strips the zeros). Band as one 2-character cell ("4A"). Classification is one string whose class names themselves contain " - ". |
| Foreign ETFs listed in Tel Aviv (iShares, Invesco) | TASE | market.tase.co.il/en/market_data/f-etfs, **CSV** | Hand download | No fee or exposure columns. Fees come from Yahoo, asked for the same ISIN's listing abroad (`marketdata/fee_listings.json`, found by `yfinance.Search(ISIN)`, one ticker per share class, never by name; old#388), or from a manual entry. iShares' and Invesco's terms forbid copying their sites' content (checked 07/12/2026), so their pages are not read automatically: an issuer's own figure goes into the file's `issuer` field from the issuer's page or factsheet, read by the maintainer by hand. |
| Official Hebrew names of funds, ETFs and shares (the names tik shows) | TASE, Maya | The same four lists from the Hebrew pages: maya.tase.co.il/he/funds/mutual-funds (Download), market.tase.co.il/he/market_data/etfs, f-etfs and shares (CSV) | Hand download, the same day as the English ones (the catalog builders refuse another day, or a list with other securities) | The same securities and columns as the English list, under Hebrew headers; the date line is "נכון ל- DD/MM/YYYY", Maya's dates are DD.MM.YYYY, gershayim are two apostrophes. ETF names are full (up to about 80 characters); mutual fund and foreign ETF names are cut at 25 characters and abbreviated, share names at 15. Names are typed to be read right to left (some hold U+200F marks, which tik keeps). Of the English lists only the ETFs' `Full Name` is a readable name; the rest are Latin abbreviations. Read by `marketdata/fund_catalog.py` and `catalog.py`, shown through `marketdata/names.py`. |
| A fund bought abroad (UCITS ETF, no TASE number): asset mix (stocks, bonds, cash) | Yahoo; first the committed Foreign ETFs catalog, by ISIN | `yfinance.Ticker(symbol).funds_data.asset_classes` | Yes, by the refresh job only (old#261): one request per ticker per day, the same session as the fee job; the catalog by ISIN needs no request | Fractions of 1 under cashPosition, stockPosition, bondPosition, preferredPosition, convertiblePosition, otherPosition. A missing key is unknown, not 0; the sum must be 0.95 to 1.05; negative or above 1.05 (leveraged, inverse) and all zeros are not used. Only stocks, bonds and cash are read, as a labelled estimate; no region or style. Looked plausible on index, factor and bond ETFs (not checked against the issuers, whose terms forbid copying). |
| Israeli shares and ETFs by symbol (ticker catalog) | TASE | market.tase.co.il, "Market Data - Shares" and the two ETF lists | Hand download | See `tik/marketdata/catalog.py`. |
| A foreign security's Yahoo ticker (bought through Otsar: no ticker in its reports) | Yahoo | `yfinance.Search(ISIN)`, else Otsar's own symbol when it is ticker-shaped (`marketdata/found_tickers.py`, old#547) | Yes, by the refresh job at run time: at most once a week per security, `.TA` and `.SG` listings dropped, accepted only when its closes match the holdings report prices within 2% | Stored as the security's found ticker (below a report's, above nothing; a ticker the user sets wins). Nothing verified: Data asks for the ticker. Otsar's current-holdings export fills `ISIN` only for a foreign bond, not for foreign shares or ETFs (old#555): for those its symbol is the route. |
| A mutual fund's daily prices (about 5 years) and its fee history | TASE, Maya | maya.tase.co.il/he/funds/mutual-funds/NUMBER, the fund page's price CSV | No (as above) | One fund per file. See "Maya price file" in the plan. Imported through Data like a report. |
| A mutual fund's recent prices (about a year) and its actual share, FX and bond exposure | Funder | funder.co.il/fund/NUMBER | **No, not by the hosted server**: robots.txt allows fund pages, but the terms of use (section 14) forbid automated collection, and the hosted server gets HTTP 403. Run only from a person's own computer, by their decision (`tik refresh-market-data --funds`, one request per fund per run, old#399) | JSON inside the page (`fundGraphData`, `fundHoldingItemsData`). In the local refresh; the hosted refresh skips it. |
| Pension funds and tracks: monthly return, total assets, fees, stock / foreign / FX exposure | Capital Market Authority, Pensia-net | data.gov.il/he/datasets/cma/pensia-net, three CSVs (1999-2022, 2023, 2024-today) plus a field list | **No** (checked 28/11/2026): robots.txt disallows only `/api/`, but a plain request to the dataset page or a file address gets CloudFront's 403, and the file list is loaded from `/api/`. Hand download | 2024-today is Windows-1255 and ends in `CURRENT_DATE`; the older two are UTF-8 and end in `REPORTING_YEAR`. `FUND_ID` is the income-tax approval number. `REPORT_PERIOD` is `yyyymm`. Amounts in millions of ₪; the three exposures are amounts too, not percentages (verified 27/11/2026: stock exposure ÷ total assets equals the XML's %). The first file (named 1999-2022) starts in 2011-10. Plain decimals, blank = unknown. No asset mix. tik reads it from an upload (Data, or `tik import FILE`); `marketdata/pension_tracks.py`. |
| Gemel and study funds: the same, plus specialization | Capital Market Authority, Gemel-net | data.gov.il/he/datasets/cma/gemelnet, three CSVs plus a field list | **No** (checked 28/11/2026): the Gemel-net dataset page answers the same CloudFront 403, and its file list is under `/api/` too | Same layout as Pensia-net, plus `TARGET_POPULATION`, `SPECIALIZATION`, `SUB_SPECIALIZATION`. The 1999-2022 file is about 53 MB (155k rows, 1,673 tracks): tik's limit for these files is 100 MB. Its track ids never overlap Pensia-net's. |
| Pension tracks' **asset mix** (10 main classes, designated bonds on their own line) | Capital Market Authority | pensyanet.cma.gov.il, "Simple search": all funds (כל הקרנות והמסלולים), one month in both date boxes ("last 12 months" unticked), then the third grey icon (next to the printer) opens the XML section: level "track data" (נתוני מסלולים), assets "summary by main groups" (סיכום לקבוצות ראשיות), one month | **No** (checked 28/11/2026): robots.txt redirects to a maintenance page and the XML export is an interactive form behind a bot filter. Hand download | Pick at least one fund ("all" works) or it refuses with "אנא בחר לפחות קרן אחת". Assets are one month per file. XML `ROWSET/ROW`: `ID_KRN`, `TKF_DIVUACH` (yyyymm), `ID_SUG_NECHES` and its name, `SCHUM_SUG_NECHES` (thousands of ₪), `ACHUZ_SUG_NECHES` (%), `ID_MASLUL_RISHUY` (the track: equals the CSVs' `FUND_ID`; `ID_KRN` is the fund), `ID_SUG_NECHES_KVUTZA` (the group; 2 = the 10 main classes, which add up to 100%; 1000 = exposures as % of the track's assets, not part of the 100% and may exceed it: 4751 stocks, 4752 foreign, 4761 FX; tik uses 4751 for the stock share, old#418). One `ROW` is empty. tik reads it from an upload, detected by structure. |
| Gemel tracks' asset mix | Capital Market Authority | gemelnet.cma.gov.il (an older site) | Not found yet | A self-directed gemel IRA holds securities and needs no track mix. |
| A manager's own quarterly disclosures (full holdings, asset mix per track) | The fund manager (e.g. Phoenix: fnx.co.il, "דוחות, השקעות והצבעות") | The manager's site | Varies | A fallback when the regulator's files lack something. Phoenix's pages load their lists by script. |
| Stale or historical asset lists | data.gov.il "רשימות נכסים" | data.gov.il/he/organizations/cma | - | Stop in 2010 and 2017; not useful for current mixes. |
| Paid alternative to Maya | TASE Data Hub API | TASE | Yes, with a key | The free tier covers fund metadata only. Ask the maintainer before using it. |

## Adding a source

1. Read the site's robots.txt and terms; note in the table whether it may be fetched automatically.
2. Have the maintainer download one file (or download it in a browser they approved), and check its
   header, encoding, units and row shape. Compare with the plan.
3. Decide with the maintainer how it comes in: a committed catalog built from the file, an upload
   through Data, or a fetch in the refresh job.
4. Add the row above and the plan's description in the same PR as the importer.
