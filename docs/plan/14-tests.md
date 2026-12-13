## Tests

Backend tests in pytest, frontend tests in Vitest, and a Playwright smoke test end to end. Two fixture sets. Real reports with their expected values stay local and gitignored. Synthetic reports in the same formats are committed, so the suite runs anywhere.

- **`tests/fixtures/` (gitignored):** real sample reports, for whoever has them, plus `expected.yaml`, keyed by file name. Tests in this set are skipped when the directory is absent.
- **`tests/synthetic/` (committed):** a script `make_synthetic.py` writes fake reports with the exact sheet names, header rows, column names, action strings and quirks of each source (Excel serial dates, agorot prices, newest-first order, running balances, reversed names, zip-wrapped CSV). Values are invented, with known expected results. The code that writes each layout is in `src/tik/demo/writers/`, shared with the demo portfolio; the script holds the values.

**Per-test timeout (old#622).** `pytest-timeout` fails any backend test that runs over 300 seconds (`timeout` in `backend/pyproject.toml`), by name, instead of letting it hold a CI runner for hours. A test that must take longer marks itself `@pytest.mark.timeout(N)`: so far only `test_many_files_are_approved_together` (900 s; about a minute on Postgres, two on a loaded machine).

**`expected.yaml` schema, per file:**

```yaml
<file_name>:
  institution: otsar | excellence | spark | kraken
  report_kind: transactions | holdings
  external_account_no: <string or null>
  period: [YYYY-MM-DD, YYYY-MM-DD]        # or null
  row_count: <int>
  sums_by_type: {BUY: <amount>, FEE_CUSTODY: <amount>, ...}
  sums_by_raw_action: {<raw action>: {count: <int>, sum: <amount>}}
  column_totals: {custody_fee: <amount>, tax_il: <amount>}
  date_samples: {<raw value>: YYYY-MM-DD}  # e.g. Excel serial conversions
  transfers: [{security: <number>, quantity: <int>, date: YYYY-MM-DD, value_ils: <amount>}]
  opening_quantities: {<security number>: <qty>}   # after anchoring against the matching holdings file
  cash_open: <amount>
  cash_close: <amount>
  final_balances: {<asset>: <qty>}         # Kraken
  pre_export_balances: {<asset>: <qty>}    # Kraken, balance before the first row
```

**Required test categories (both fixture sets):**

- **Parsing:** row counts, account number, period, date conversion, sums per type and per raw action, cost-column totals.
- **Agorot handling:** value = quantity × price / 100 for shekel securities; foreign securities detected and not divided.
- **Anchoring:** opening quantities match `expected.yaml`; rolling forward reproduces the holdings snapshot exactly.
- **Running balances:** Spark and Kraken chains hold, including same-day reordering.
- **Idempotency:** importing the same file twice → zero changes.
- **Overlap:** two overlapping files → no duplicates.
- **Identical rows:** two identical rows on one day → two rows in the DB.
- **Removal:** a corrected file with one row fewer → exactly one removed in the diff.
- **Account matching:** a file from account B is not suggested for account A when A already has data.
- **XIRR:** known cases (e.g. −100 then +110 exactly one year later → 10%).
- **Indexation:** matches the CBS official calculator for a few date pairs.
- **i18n:** every key exists in both locale files.

**API and frontend tests:**

- **API:** FastAPI TestClient over the full import flow on synthetic files: upload → patch account and period → diff → commit → analytics summary. Error responses carry stable codes.
- **Contract:** a CI step regenerates the TypeScript client from the OpenAPI schema and fails if it differs from the committed one.
- **Frontend unit:** formatting helpers (money, percent, dates in both locales), i18n key parity, the diff table and the stepper's state transitions.
- **E2E smoke (Playwright):** start the backend on a temp DB, import one synthetic file per source through the UI, check that Home shows values, then switch to English and check the direction flips. A second run with a portfolio that has a single account checks that every page works with a partial setup, and a third with a portfolio that has no accounts yet checks the empty states. Another server has only the demo portfolio, where every page must have something to show (docs/plan/20-demo-portfolio.md, "Kept complete by tests").
- **Decided with the maintainer, 2026-11-07:** review checks test coverage at both levels.
  - **Unit:** the gates, and the lines and branches the change itself adds.
  - **End to end:** each user flow a change adds or alters (a page, or a step of the import wizard) gets an E2E check of that flow, written into the smoke specs. Each spec runs in every Playwright project. The E2E layer stays thin: a flow's happy path and its key states, with the details left to unit tests.
