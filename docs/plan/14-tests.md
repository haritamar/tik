## Tests

Backend tests in pytest, frontend tests in Vitest, and a Playwright smoke test end to end. Two fixture sets. Real reports with their expected values stay local and gitignored. Synthetic reports in the same formats are committed, so the suite runs anywhere.

- **`tests/fixtures/` (gitignored):** real sample reports, for whoever has them, plus `expected.yaml`, keyed by file name. Tests in this set are skipped when the directory is absent.
- **`tests/synthetic/` (committed):** a script `make_synthetic.py` writes fake reports with the exact sheet names, header rows, column names, action strings and quirks of each source (Excel serial dates, agorot prices, newest-first order, running balances, reversed names, zip-wrapped CSV). Values are invented, with known expected results. The code that writes each layout is in `src/tik/demo/writers/`, shared with the demo portfolio; the script holds the values.

**Per-test timeout (old#622).** `pytest-timeout` fails any backend test that runs over 300 seconds (`timeout` in `backend/pyproject.toml`), by name, instead of letting it hold a CI runner for hours. A test that must take longer marks itself `@pytest.mark.timeout(N)`: so far only `test_many_files_are_approved_together` (900 s; about a minute on Postgres, two on a loaded machine).

**Waits in the frontend tests (#13).** `findBy...` and `waitFor` wait up to 5 seconds (`asyncUtilTimeout` in `frontend/src/setupTests.ts`), not Testing Library's one: pages load on their first visit, which takes longer on a busy runner. A test gets 20 seconds (`testTimeout` in `frontend/vite.config.ts`), so a missing element fails by name before the test's own limit.

**No network (#79).** An autouse fixture (`no_network` in `backend/tests/conftest.py`) refuses to look up or connect to any other machine, for Python's sockets and for curl (yfinance's HTTP client, which doesn't use them); only this machine (not by curl, which is refused altogether) and the server in `TIK_TEST_PG_URL` are reachable. tik catches most fetch errors and goes on, so a refused attempt also fails the test when it ends, naming the line that made it. A test that calls `refresh` with a security to price gives it every source it would ask. Tests marked `live` are exempt; a subprocess, or a Postgres connection to a bare IP address (made in C), isn't covered.

**Tests on Postgres (#73).** Most tests check parsing, calculations and app logic, which don't depend on the database, and running all of them on Postgres takes several times as long as on SQLite. So the whole suite runs on SQLite, and CI's `postgres` job runs only the tests marked `@pytest.mark.postgres`, the same on pull requests and on `main` (decided 13/12/2026: no separate full run on `main`), split into parts (below). Each part is cancelled after 25 minutes, far above its usual length, so that a slow runner doesn't fail a passing run (#403). A CI run started by hand with `postgres=all` runs everything on Postgres (`gh workflow run ci.yml --ref BRANCH -f postgres=all`; each part then has 90 minutes), for a change to how tik uses the database; locally `just test-pg` does, and `just test-pg -m postgres` runs what CI does. The marked tests cover:

- migrations (`real_migrations` implies the mark) and everything that needs Postgres (`postgres_only` implies it too: among them the copy to a server, the app's database role, the data version's triggers, and the locks of demo builds and of imports that share a security);
- money and the other column types, constraints and the seed sync;
- locks and what happens side by side: imports, the import queue's worker, fetches, refreshes, notices, a name or a price file saved twice at once;
- input limits: ids out of range, NUL characters, too-long text;
- stored figures: the triggers on every table they may read, and the main kinds of write checked against a fresh computation (the rest in a whole run on Postgres);
- access control: sign-in, members, invitations, people, the demo, portfolio scoping;
- one pass through each main flow: upload and approve, a rebuild, a fetch, a refresh, the main pages (Home, Returns, costs, allocation, transactions, securities).

**Slow setups are shared (#549).** Every test keeps a database of its own, and usually an app; what gives every test the same result is worked out once:

- **Per test process** (`backend/tests/shared_setup.py`, a plugin): the SQL of a statement (SQLAlchemy keeps it per engine, so each test compiled all of its statements again), the parameters of the app's routes (FastAPI works them out per app), Alembic's migration files, and the text of a PDF, by its bytes. It is kept by what it was made from, never by test, so nothing a test wrote reaches another. It reaches into those libraries, so an upgrade of one may break it: it then fails at once, in every test, and each part can be taken out on its own.
- **A migrated database** is a copy of a template (`upgrade_from_template` in `backend/tests/conftest.py`), and upgrading one that is at head already does nothing. Tests marked `real_migrations` replay the revisions.
- **The whole demo**, which takes many seconds to build, is built once in a run for each day asked for, by the first of the run's processes to ask, and copied: a test takes the `lay_demo` fixture and calls it before anything opens the database (`backend/tests/demo/shared.py`). Tests about building build their own, the bank's files only where those are enough (`small` in `test_build.py`).
- **The stored figures' warming on Postgres** (tests marked `stored_figures`) runs at a portfolio's first change in the app and when the app stops, not after every change: the home page's figures and the Data checks stored at the first are then compared with fresh ones, so a change that the data version missed is still found. Warming after every change took most of the `postgres` job's time. Each stored answer a test's own request gets is compared too; one that was just computed isn't computed again.

A new slow test first looks for a setup to share, or for smaller data; `--durations=30` in CI's log and the `backend-test-times-N` artifacts name the slowest.

**Tests in parts (#474).** CI's `backend` and `postgres` jobs each run their tests in parts, side by side on runners of their own, as nearly all of a job's time is pytest (decided with the maintainer, 26/12/2026, #435: split both, as either could be the slower). `pytest --part=N/M` (`backend/tests/parts.py`, a small plugin) sorts the ids of the selected tests and takes every M-th, starting at the N-th:

- every test is in exactly one part, whatever order a machine collects in, and a new test needs nothing: no list of files or of durations to keep;
- the tests of a slow file, which sort next to each other, are spread over the parts, so the parts take about as long as each other;
- the selection (`-m`) comes first, so the marked tests are split evenly too.

`backend/tests/test_ci_parts.py` runs each part's command, as `ci.yml` has it, on a small suite and checks that together they hold every test once, also after a file is added. The coverage gates are checked on the parts' coverage combined (docs/plan/15-code-quality-and-ci.md, "Parts"). `just test` and `just test-pg` run everything in one go.

**End-to-end tests in parts (#546).** CI's `e2e` job runs in two parts too, by Playwright's own `--shard=N/M` (decided with the maintainer, 27/12/2026: `e2e` in two and `postgres` in three, as pull requests waited for these two longest). Playwright cuts its list of tests, which goes project by project, into even stretches, so with two parts one has the Hebrew projects and the other the English ones. Each part starts all the servers for itself, with fresh data. **So a spec never relies on what another test wrote:** it makes its own portfolio, or uses one `e2e/seed.py` made for it; one that changes the seeded data runs in one project (or one per language), and what others read there doesn't depend on it. `frontend/src/e2eParts.test.ts` gives the real Playwright each part's arguments, as `ci.yml` has them, and checks that the parts together list every test once. `just e2e` runs everything in one go.

**Whole runs belong in CI (#548, decided with the maintainer, 27/12/2026).** Headless workers share one computer, and whole suites side by side overload it, while CI runs the same tests in minutes, on drafts too. So in a worker's worktree (a folder named `tik-issue-N`, as the orchestrator makes it) `just test`, `just test-pg`, `just e2e` and `pytest` refuse to start a whole run and say to push instead (`scripts/whole_suite.py`; for pytest through a plugin, `backend/tests/whole_suite.py`):

- a run is whole when it names no test file or folder, or more than half of all test files; `-k` and `-m` don't make it smaller, as pytest still loads every file. `just test` is always whole;
- a run that names fewer starts as before, but pytest uses at most 4 processes, whatever `-n` says;
- `TIK_WHOLE_SUITE=1` lifts both, for when GitHub Actions can't run. Other checkouts, a person's or CI's, never notice;
- the whole frontend unit suite (`npm test`) isn't refused: it wasn't part of the decision.

**The backup's test (#173)** dumps a migrated database with `tik backup` and restores it into an empty one. It needs `pg_dump` and `pg_restore` of the server's major version: without them it is skipped on a developer's machine and fails in CI (where `CI` is set), so it can't stop running unnoticed.

A whole file is marked with `pytestmark`, or single tests where the rest of the file is slow or says nothing about the database. **Code that uses locks, raw SQL or a new column type gets a marked test, and so does a bug that only Postgres shows.** A slow test is worth marking only when it covers something no faster marked one does, or the job grows back.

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
