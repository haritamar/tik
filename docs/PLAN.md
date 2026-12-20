# Design: tik, a Portfolio Analysis Tool

What tik does and why: the design and its decisions, one file per section. Read only the files
your work touches. What is open, in progress or left as a follow-up is in GitHub issues (one
milestone per body of work); an open item here names its issue. See AGENTS.md, "The plan and the
issues".

A reference like `docs/PLAN.md, "Version pins"` names a heading or a paragraph's title:
`grep -rn "Version pins" docs/plan` finds it. "Phase N" in a decision is when it was made, not work to come.

- [Goals and principles](plan/01-goals-and-principles.md)
- [Stack and repo layout](plan/02-stack-and-repo-layout.md)
- [Data model](plan/03-data-model.md)
- [Transaction types and the portfolio boundary](plan/04-transaction-types-and-the-portfolio-boundary.md)
- [Parsers](plan/05-parsers/00-overview.md)
  - [Otsar Ha-Hayal: transactions (`.xls`)](plan/05-parsers/01-otsar-ha-hayal-transactions.md)
  - [Otsar Ha-Hayal: holdings (`.xlsx`)](plan/05-parsers/02-otsar-ha-hayal-holdings.md)
  - [Excellence: transactions](plan/05-parsers/03-excellence-transactions.md)
  - [Excellence: end-of-day portfolio (preferred holdings report)](plan/05-parsers/04-excellence-end-of-day-portfolio.md)
  - [Excellence: holdings (online balances, `יתרות מקוונות`)](plan/05-parsers/05-excellence-holdings.md)
  - [Kraken: ledger through the API (`ingest/kraken_api.py`)](plan/05-parsers/06-kraken-ledger-through-the-api.md)
  - [Manual history (`importers/manual.py`)](plan/05-parsers/07-manual-history.md)
  - [Spark: transactions](plan/05-parsers/08-spark-transactions.md)
  - [Spark: holdings](plan/05-parsers/09-spark-holdings.md)
  - [Phoenix: pension funds (PDF, `importers/phoenix.py`)](plan/05-parsers/10-phoenix-pension-funds.md)
  - [Clal: pension funds (PDF, `importers/clal.py`)](plan/05-parsers/11-clal-pension-funds.md)
  - [An unreported period (pension accounts, `reconcile/unreported.py`)](plan/05-parsers/12-an-unreported-period.md)
  - [An estimated stretch after the latest report (pension accounts, `reconcile/track_link.py`, `reconcile/track_estimate.py`, old#128)](plan/05-parsers/13-an-estimated-stretch-after-the-latest.md)
  - [Kraken: Ledgers (CSV inside a zip)](plan/05-parsers/14-kraken-ledgers.md)
  - [Interactive Brokers: Flex Query report (XML, `importers/ibkr.py`)](plan/05-parsers/15-interactive-brokers-flex-query-report.md)
  - [Interactive Brokers: Flex Web Service (`ingest/ibkr_api.py`)](plan/05-parsers/16-interactive-brokers-flex-web-service.md)
  - [Clal: managers' insurance policy (PDF, `importers/clal_policy.py`, old#236)](plan/05-parsers/17-clal-managers-insurance-policy.md)
  - [Otsar Ha-Hayal: monthly holdings statement (`.xls`, older layout)](plan/05-parsers/18-otsar-monthly-holdings-statement.md)
  - [History before the transactions (Otsar monthly statements, `analytics/early.py`, old#285)](plan/05-parsers/19-history-before-the-transactions.md)
  - [Phoenix: managers' insurance policy (PDF, `importers/phoenix_policy.py`, old#429)](plan/05-parsers/20-phoenix-managers-insurance-policy.md)
  - [Otsar Ha-Hayal: mortgage statements and notices (PDF, `importers/otsar_mortgage*.py`, #30)](plan/05-parsers/21-otsar-mortgage.md)
  - [Tax Authority: deals near a home (HTML saved as `.xls`, `importers/tax_sales.py`, #361)](plan/05-parsers/22-tax-authority-deals.md)
- [Import pipeline](plan/06-import-pipeline.md)
- [Anchoring and start date](plan/07-anchoring-and-start-date.md)
- [Market data](plan/08-market-data.md)
- [Fund metadata](plan/09-fund-metadata.md)
- [Analytics](plan/10-analytics.md)
- [API](plan/11-api.md)
- [User interface](plan/12-user-interface.md)
- [Storage, backup and hosting readiness](plan/13-storage-backup-and-hosting-readiness.md)
- [Tests](plan/14-tests.md)
- [Code quality and CI](plan/15-code-quality-and-ci.md)
- [Open questions and edge cases](plan/17-open-questions-and-edge-cases.md)
- [Pension and gemel track data](plan/18-pension-and-gemel-tracks.md)
- [Feedback and the error log](plan/19-feedback-and-error-log.md)
- [Demo portfolio](plan/20-demo-portfolio.md)
- [Connector for AI assistants](plan/21-connector-for-ai-assistants.md)
