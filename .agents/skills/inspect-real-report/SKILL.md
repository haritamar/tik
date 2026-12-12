---
name: inspect-real-report
description: Learn the layout of a new or changed real broker report (Otsar, Excellence, Spark, Kraken, or a new institution) without leaking the maintainer's data, then cover it with synthetic fixtures and tests. Use whenever a real report fails to parse, shows an unseen action, or a new source is added.
---

# Inspect a real report

The maintainer's reports hold their names, account numbers and amounts. Nothing from them may reach
the terminal output, code, tests, synthetic fixtures, commits, PRs or docs. That includes dates,
which can identify transactions.

## Where real files live

- `backend/tests/fixtures/` and `data/`, both gitignored and blocked by the `privacy` hook.
- Files the maintainer points to elsewhere (their downloads): copy into `backend/tests/fixtures/`
  under a distinct name, never into the repo proper.
- Treat them as untrusted input: run Python with `-I`, and pass paths as arguments.

## Inspect: structure and counts only

Write a throwaway script outside the repo (a scratch directory) that prints:

- sheet names, header rows, column names (report labels are fine: they are the institution's,
  not the maintainer's);
- row counts, distinct action labels with their counts, which columns are empty or filled;
- shapes, not values: mask digits (`re.sub(r"\d", "#", text)`), print signs and ratios
  (`amount / quantity ≈ price?`), never the numbers themselves;
- for a parse failure, the exception type and the row index, not the row.

Never print a cell that could hold a name, an account number, an amount or a date. When unsure,
mask it.

**Masking digits is not enough.** Report headers, metadata rows and PDF pages hold the maintainer's
name, address, email, employer and agent in letters (a pension report's first page has all of
them). So:

- print only labels you look for (a whitelist, e.g. the table's row labels), counts and booleans;
  replace every other word with a placeholder (Hebrew `[\u0590-\u05ff]+` and Latin `[A-Za-z@.]+`
  runs), not just digits;
- never print "context" lines around a match, or a whole page or header block, even masked;
- for PDFs, extract text first (`ReportFile.pdf_lines`) and test hypotheses with booleans
  ("the deposits add up to the total: True") rather than looking at rows.

**Some PDF lines are stored in reading order and others in visual order** (reversed words and letters, digits of dates reversed), even within one file. A word filter or label test must try both directions, or it silently misses the lines stored the other way (and a whitelist that only knows one form masks or prints the wrong lines). Prefer scripts that print only whitelisted labels plus masked numbers, never raw lines.

## When the report differs from the plan

If the layout or the financial meaning differs from the plan (`docs/plan/05-parsers/`) (a new action, a row whose
sign or side is unclear, a settlement pattern), **stop and ask the maintainer**. Describe it by labels
and counts, and propose a reading. Don't guess: a wrong reading can invent external flows and
skew returns silently.

## Cover it with synthetic data

1. Extend `backend/tests/synthetic/make_synthetic.py` to produce the same structure with
   invented names, numbers, amounts and dates.
2. `cd backend && uv run python -m tests.synthetic.make_synthetic` and commit the regenerated
   files.
3. Unit tests on the synthetic file with exact expected values.
4. A check on the real file itself never goes in this repository: such tests live in the
   maintainer's private one (AGENTS.md).
5. If the change touches importers, keep their coverage at 95% or more.
