## Stack and repo layout

A FastAPI backend in Python and a React + TypeScript frontend with Mantine. All domain logic lives in the backend package; the API is a thin layer over it, and the frontend only talks to the API. It runs locally by default, on SQLite and a data folder; the database and the raw-file store are configurable, so it can also run as a server for several signed-in users (see Storage, "Hosted mode").

**Backend**

| Concern | Library | Note |
| --- | --- | --- |
| Runtime, deps | Python 3.14, uv | 3.14 for coverage's `sys.monitoring` core (branch coverage is slow on the older tracer); ruff targets py313 so `except (A, B):` keeps its parentheses (PEP 758 drops them under py314) |
| API | FastAPI, uvicorn, pydantic v2 | OpenAPI schema is the contract with the frontend |
| DB | SQLAlchemy 2, Alembic | SQLite locally, Postgres (psycopg 3) hosted; both are tested in CI |
| Read xlsx | own reader (stdlib zip + XML) | openpyxl rejects Otsar's holdings export; see Parsers. openpyxl only writes: the demo portfolio's reports and the synthetic fixtures |
| Write xlsx, xls | openpyxl, xlwt | The demo portfolio's reports; see Demo portfolio |
| Read legacy xls | xlrd | Otsar transactions export |
| Read PDF | pypdf | Pension and insurance reports |
| Read XML | defusedxml | Uploaded files: entities and DTDs are refused |
| XIRR | pyxirr |  |
| Prices | yfinance (ETFs, stocks, crypto), Funder (Israeli mutual funds and bonds) | Per-security ticker, checked against the reports' own prices |
| HTTP | the standard library | CBS, Bank of Israel and the broker APIs |
| Sign-in, keys | PyJWT (OpenID Connect), google-auth (Google Cloud), itsdangerous, cryptography | Hosted mode |
| Tests | pytest, FastAPI TestClient |  |

**Frontend**

| Concern | Library | Note |
| --- | --- | --- |
| Build | Vite, React, TypeScript (strict) |  |
| Components | Mantine (core, hooks) | Native RTL through `DirectionProvider` |
| Charts | Small SVG components of our own (`frontend/src/charts`) | No chart library; see API, "Charts" |
| Data fetching | TanStack Query | Caching, loading and error states |
| API client | openapi-typescript + openapi-fetch | Types generated from FastAPI's OpenAPI schema |
| Routing | wouter | Hash routes |
| i18n | react-i18next | `he.json`, `en.json` |
| Tests | Vitest, Testing Library, Playwright (smoke) |  |

Use current stable versions, pinned in `uv.lock` and `package-lock.json`.

**Version pins (decided in phase 0):** ESLint 9, because `eslint-plugin-jsx-a11y` does not support ESLint 10 yet. TypeScript 5.9, because `openapi-typescript` requires TypeScript 5.x (and `typescript-eslint` does not support 7). Import order is enforced with `eslint-plugin-simple-import-sort`. Lift these pins once upstream catches up. **Accepted risk:** `npm audit` reports a moderate ReDoS in `minimatch` < 11.0.1 (GHSA-g3hv-75wg-m249), pulled in by ESLint 9 and `eslint-plugin-jsx-a11y` (3.x), `openapi-typescript` via `@redocly/openapi-core` (5.x), and `typescript-eslint` via `@typescript-eslint/typescript-estree` (10.x). There are no patched 3.x, 5.x or 10.x releases. Forcing 11.x through npm `overrides` was tried and rejected: jsx-a11y and redocly call minimatch's removed default export, which crashes `jsx-a11y/label-has-associated-control` at lint time. The risk is low (dev-only tooling, glob patterns come from our own config). Revisit when those packages upgrade.

**Run modes:**

- **Dev:** `uvicorn` on port 8000 (another worktree: its own ports, `frontend/ports.ts`) and the Vite dev server with `/api` proxied to it.
- **Local "prod":** `tik serve` builds nothing at runtime; FastAPI serves the prebuilt `frontend/dist` as static files and the API under `/api`, on one port, opening the browser.

```
tik/
  AGENTS.md            # how to run, test and change it; conventions; workflow (CLAUDE.md imports it)
  .agents/skills/      # multi-step procedures (Agent Skills format); .claude/skills links here
  docs/PLAN.md         # this design's index; its sections are in docs/plan/
  justfile             # dev, test, build, serve, gen-client and more
  Dockerfile           # one image: the API, the built frontend and a Postgres client
  backend/
    alembic/           # migrations
    src/tik/
      cli.py, config.py, access.py (who may open what), storage.py (object storage)
      db/              # models, types (Money, UTCDateTime), seed mappings, locks, backups
      importers/       # one parser per report type, detection, spreadsheet and PDF reading
      ingest/          # staging, matching rows to securities and accounts, diff, window replacement,
                       # the raw store, the upload queue, broker APIs (Kraken, Interactive Brokers), rebuild
      reconcile/       # coverage, roll back and forward, transfers, freshness, Data Health
      marketdata/      # the refresh job: prices, FX, CPI, splits, fund data, catalogs
      analytics/       # flows, returns, series, costs, allocation, classification, fund facts
      demo/            # the demo portfolio: invented reports, the build and its replacement
      diagnostics/     # masking for the error log
      api/             # the app, dependencies, schemas, and one router per area in routes/
    tests/
      synthetic/       # invented reports in the real formats, made by a script; committed
      fixtures/        # real sample reports, if you have any: local only, gitignored
  frontend/
    src/               # api (generated client), i18n (he.json, en.json), pages, charts, shell, ...
    e2e/               # Playwright tests
  data/                # gitignored: the database, raw/, backups/
```

Store money as Decimal (up to 12 decimal places: Kraken ledgers carry 10), never float. The API sends money as strings to keep precision; the frontend formats them, never does arithmetic on them. Dates as `date` (ISO strings in the API); Kraken also keeps a UTC timestamp.
