## Goals and principles

A tool that ingests official broker reports, normalizes them into one transactions table, and computes holdings value, cash flows, nominal and real XIRR, and costs.

**Supported sources:** Otsar Ha-Hayal (a bank's securities account), Excellence and Spark (brokerage, provident and study-fund accounts), Interactive Brokers, Kraken, and the pension funds and managers' insurance policies of Phoenix and Clal. Any other history can be entered as a manual file.

**Guiding principles:**

- **Official reports first.** Transactions come from the institutions' own reports (files, or their APIs). Where those can't help (history older than an export allows, an account with no exports at all), a manual-history file is allowed, always labelled "manual" wherever it affects a figure. Metadata (fees, equity exposure, ticker mapping) and missing prices may also be entered by hand. Decided with the maintainer, 2026-11-07, replacing "official reports only".
- **Multiple portfolios.** The DB supports several users, each with their own accounts. Each portfolio has any subset of sources, from one account to all of them; accounts exist only once a report creates them. Nothing in the code, UI or analytics may assume a specific source is present (e.g. no USD or crypto views when a portfolio holds nothing foreign).
- **Idempotent imports.** Importing the same file twice changes nothing; an overlapping file only fills gaps. Every import shows a diff for approval before writing.
- **Correct or loud, never silently wrong.** Every import runs a completeness check against the holdings report. On a mismatch, the app shows what is missing instead of a return figure.
- **Raw files are kept.** Every uploaded file is stored, so after a parser fix the DB can be rebuilt from all files.
- **Bilingual UI.** Hebrew (RTL) by default, English available, switchable at runtime.
- **Out of scope:** trading or moving money (the broker API keys tik uses can only read), exact tax computation, investment advice.
