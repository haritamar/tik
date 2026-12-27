## Parsers

Every parser implements one interface: `detect(file) -> score` and `parse(file) -> ParseResult`, which holds institution, report\_kind, external\_account\_no or None, period\_from/period\_to or None, as\_of, and normalized rows with raw\_json. A row whose action is not mapped gets type=UNKNOWN and is never dropped.

Column names and action strings below are the institutions' own Hebrew labels, quoted exactly. Match them literally after normalization.

**Shared rules:**

- Locate the header row by column names, never by a fixed row number.
- Normalize strings before comparing: strip, collapse whitespace, unify quote marks (`״`, `"`, `''`) and geresh.
- The security number is the identity key. Security names are unreliable (Spark renders some names reversed because of bidi).
- TASE shekel securities are quoted **in agorot**. Value = quantity × price / 100. Verified across all sources.
- Actions resolve through `action_mappings` by institution + raw\_action, plus an optional regex on the description.

**Implementation decisions (phase 2):**

- **Reading spreadsheets.** `.xlsx` is read by a small, tolerant reader straight from the sheet XML (`importers/workbook.py`), because Otsar's holdings export breaks strict readers: its writer omits cell positions and writes blank cells as numeric cells holding a space. Rows, cells and a string's runs are read only where the format puts them (`sheetData/row`, `row/c`, `si/r/t`). Numbers come from the XML text straight into `Decimal`. Legacy `.xls` goes through xlrd, whose floats become `Decimal(repr(x))`. A sheet is rows of `str | Decimal | None`.
- **Pipeline:** `detect` (every parser scores, best ≥ 0.5) → `parse` (file only, never the DB) → `classify` (action mappings: matching rules by priority, then specificity: condition and regex, the regex first when one rule has only a regex and another only a condition) → `finalize` (type-dependent rules, e.g. Excellence signs). `parse_file` runs all four.
- **Income rows** (DIVIDEND, INTEREST) keep their security but carry no quantity: they don't move units.
- **Amount convention:** `amount_ccy` is the signed effect on cash from the account's point of view: the account's own cash for cash\_model=inside, the linked checking account for outside (Otsar's `תמורה`). Cost components are positive costs; a refund is negative. A Kraken deposit's `amount_ccy` is the gross less its fee (what reaches the account), with the fee in `commission`.
- **Correct or loud while parsing:** each parser checks the invariants its reports satisfy and raises `ParseError` when one breaks instead of guessing:
  - Otsar: `תמורה = תמורה ברוטו + עמלה + מס בארץ + מס בחו"ל` on every row, `עמלת דנ"פ` within `עמלה`, a known currency (`ש"ח` or `USD`), no row marked `סיבת אי-ביצוע`; pending orders and their expiries, and exchange cancellations, pair exactly or fail (see Otsar: transactions).
  - Agorot: on every shekel row with a price (Otsar buys, sells and redemptions, checked after classification so that dividend rows still reach the mapping step; Otsar holdings and monthly statements, Excellence transactions and shekel holdings, Spark transactions and holdings), quantity × price / 100 matches the value or total within 0.5% (displayed prices are rounded).
  - Numbers: a non-empty cell that isn't a readable number raises, so a cost column never silently becomes zero. Accepted forms: thousands separators, %, currency signs, parentheses or a trailing minus for negatives, the Unicode minus. A comma is accepted only as a thousands separator, so `0,25` or `1.234,50` (a decimal comma) is rejected as ambiguous.
  - Spark: rows newest-first.
  - Excellence: foreign-currency rows only in the known foreign patterns (see Excellence: transactions), and no negative amounts outside interest reversals and cancelling settlement pairs. Anything else foreign fails loudly; foreign dividends are not supported yet. Amounts are signed by type in `finalize`. Only BUY, SELL, deposits, withdrawals, interest, dividends, fees, TAX, TAX\_REFUND and FX\_CONVERSION have rules; mapping an Excellence action to any other type fails loudly until a rule exists. Because amounts are unsigned while actions are classified, `amount_positive`/`amount_negative` mapping conditions never match for Excellence.
  - Kraken: spend/receive paired one-to-one; an autoallocation pair moves one asset between two wallets, nets to zero and has no fee; no crypto-to-crypto trades; no blank refid; `feecurrency`, when present, must be the row's own asset.
- **Format quirks:**
  - Excellence: the cash-sweep interest row's `שווי כולל בשקלים` is gross, so the received amount is gross − `סכום מס ישראל`. A cash-sweep row in holdings becomes reported cash.
  - Excellence holdings: a foreign security's currency is not stated anywhere in the file, so it is left unset with a warning, for the security drawer to fill in.
  - Spark: for cash rows, the "security name" column is the description; for transfers it holds the account holder's name, so it is stored and never logged.
  - Otsar: on transfer rows (`העברה חיצונית מח-ן`, with or without a security) the gross is zero and `תמורה` consists entirely of fees and taxes. The transferred units are valued separately, at quantity × price / 100.
  - Kraken: the period comes from the export's member file name when present, otherwise none. FEE-credit rows are skipped with a warning. CRYPTO\_BUY takes the receive row's txid and the refid as group\_ref; its quantity is receive.amount − receive.fee. `earn` keeps its subtype as raw\_description, which drives the reward/autoallocation mappings.
- **Tests:**
  - `make_synthetic.py` builds every report type with the real formats' quirks from invented data, plus `expected.yaml`, whose values are written by hand from that data, never taken from parser output. The output is byte-for-byte reproducible, and a test fails if the committed fixtures drift from the generator. The quirks covered: serial dates, agorot, positive-only amounts, newest-first order, a reversed name, a space-valued numeric cell, a row without cell positions, legacy assets, a FEE row, 10-decimal amounts, a UTC time that is the next day in Israel, and a zip-wrapped CSV.
  - Tests on real reports (local only) fail with a label, never the values.
