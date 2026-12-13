### History before the transactions (Otsar monthly statements, `analytics/early.py`, old#285)

An Otsar account can have monthly holdings statements from before its transactions export begins. Its values, returns and chart run from the first of them. Everything before T (the transactions' first day) is labelled as estimated; everything from T on is exactly what it is without the statements.

**Why it can be estimated.** An Otsar account has no cash in tik (cash model outside): buys are paid from the bank and sales go back to it. So a change in a security's units between two statements is an external flow of the account. Only its price and day are unknown.

**Decided with the maintainer, 06/12/2026:**

- Values, plus estimated flows and returns, before T, labelled.
- A change in the units of a security that is in both statements is priced at the midpoint of the two prices.
- Income before T (dividends, interest) is left out, and every return that includes the estimated part says it is understated by it.

**Decided with the maintainer, 08/12/2026:**

- A security that appears is bought at its price in the first statement that has it; one that disappears is sold at its price in the last one that has it. No market prices are mixed in.
- The estimated trade is dated in the middle between the two statements.

**What is computed:**

- **On a statement's day** the account is worth what the statement says: its own shekel values (the quantities times its prices in a security's own currency). **Except where Maya has the security's price for that day** (a mutual fund whose Maya file was added; old#575, decided with the maintainer 11/12/2026): the bank's statement copies the fund's published price, sometimes days late, so that line is valued at the statement's quantity times Maya's price, and the estimated trades and prices between statements use the same price (no jump on the statement's day). The rest of the statement is unchanged. The account's value on such a day may then differ from the statement's printed total by the stale prices' difference: accepted, tik's figure is the more accurate one, and nothing says the statement's price was stale. The history's first day is the day after the first statement, whose holdings are the opening, as for any opening.
- **Between two consecutive statements** each change is one trade, on the middle day (rounded up, so never the first statement's own day, whose holdings are known). A price moves in a straight line from one statement to the other, through the trade's price on the trade's day, so the value doesn't jump when the units change. A security that appears or disappears has no gain, in its own currency, between its trade and its statement.
- **The last "statement" is the opening position at T**, on the day before T, at the market prices the exact history values it with: the two parts meet at one value. A statement of that very day adds nothing and is left aside.
- **A dollar security's** trade and the days between statements use that day's stored rate, so the refresh fetches rates from the first statement on. While one is missing, the estimated history starts the day after the first day with every rate it needs (`history_from_rate`, or `history_from_no_rate` with no rate at all, naming the currency), the same for an account, a security and a tag, so a missing rate never takes away a figure that was there without the statements.
- **While an admin is asked about a security's currency** (old#335), the estimated days priced in it are marked as approximate, like the exact ones, and so is each estimated trade of it when it becomes a flow, so a return worked out from the flows alone names it too (old#493). A statement's own shekel value doesn't rest on it.
- **One security replaced by another** of similar value is a sale and a purchase, with no question: on the same day and at near-equal values the account's return is about the same either way.

**From T on nothing changes, not by an agora.** Old statements are kept out of everything the exact history uses (`reconcile/early_reports.py`, the holdings reports dated before the covered segment, except the one the positions are worked out from):

- their prices are used in a lookup only for a day nothing else prices (a figure can appear that way; none changes);
- the refresh fetches no prices for them, and doesn't check fetched prices against them. A security only they have needs no market data: no ticker, fee or price question, and no failed fetch;
- when a later holdings report doesn't fit the transactions, they are neither the culprit nor a state to fall back to (`last_state.py`), so importing one doesn't change what the account counts at, in whichever order the files came. A report of the day before T isn't an old one here: positions roll forward from it, and it is treated as before (old#393).

Splits are therefore no problem for prices: statement prices are as traded and never meet Yahoo's adjusted closes.

**Worked out on every use, never stored** (departs from the issue's "recomputed on commit and rebuild, like the pension's unreported period"; same outcome for the user). T moves not only with an import but with quiet days, a chosen start, a merged security or an answer, and an account that fails a check is counted at an earlier state with a T of its own, so a stored row would need deriving again in all those places. Computed, it is always right: a statement added between two others, replaced (two statements of one date: the one imported last counts) or removed, and transactions that reach further back, change it by themselves. The estimated trades are in no table, so Transactions lists only what reports say, its totals start at T, and Costs starts at T (the statements have no costs).

**Edge cases (settled 08/12/2026):**

- **A missing month:** two statements up to 100 days apart (about a quarter, so quarterly statements work) are estimated as any two. Over a longer gap the history starts at the statement after it and the page says so (`statements_gap`), also between the last statement and T. Shorter than the pension's 12 months, since here both the prices and the day of every trade come from the two ends.
- **A statement that lists nothing** counts: nothing was held.
- **What looks like a split or bonus** is asked on Data, never guessed: the units change by at least a quarter (25% more, or 20% fewer), and the change is nearer to "same value" (a split) than to "same price" (a trade): in the security's currency, the value changes by a smaller factor than the price. So the price moved against the units, by more than the square root of their change: doubled units are asked about once the price is down by about 30%, halved ones once it is up by about 41%. A split in a month when the price also moved a lot is therefore asked about (#19). A purchase or sale isn't when the price moved less than that, or the same way as the units; a purchase after a fall (or a sale after a rise) can be, since the statements can't tell it from a split: at the smallest change, 25% more units, a price down by about 11% is enough, and at 50% more, about 18%. Answering "no" counts it as the trade it was. As a trade it would show a large false gain or loss; as a split, none. Until it is answered nothing before it counts (`statements_wait_for_answer`). Yes: the units change at no cost, on the middle day. No: a trade as any other. The answer counts only while the statements still look like a split (one may be replaced). It is kept in `statement_changes`, for the account, the security and the two statements' days, so another statement between them asks again. It survives a rebuild and a merge of securities, and can be changed. `GET/POST /health/splits`, `DELETE /health/splits/{id}`.
- **Units that moved to another account** of the portfolio: a sale here and what came in there. The two may be days apart, so neither side cancels, as for a transfer whose sides are on different days; the total has no gain from it.
- **A security that matured or stopped trading** disappears: sold at its last statement's price.
- **A security with no currency** counts at the statement's shekel value, so Data doesn't ask about a currency that only such lines lack (it does when one has a price and no shekel value, or is of the day before T). One with neither a price nor a value ends the history after that statement (`statement_unpriced`), and so does one whose two statements can only be compared through a missing exchange rate (`statement_no_rate`); both name the security. With no rate of that currency at all the note names the currency instead (`statement_no_rate_at_all`), and it isn't said next to a later start for the same currency. Data lists them with the statements too far apart (`statements_gap`).
- **A start the user chose**, later than where the transactions begin: no estimated history; they asked for a later start.
- **An older transactions file, apart from the rest** (a gap between them): not used, as before; the statements cover its days too.
- **No transactions at all, or cash inside the account:** no such history. For those there is manual history.

**Said on the page:** every figure that includes estimated days carries the day from which it is exact (`exact_from` on summary lines, this year's change and each returns row) and each response lists the accounts (`estimated_history`); the UI marks them and says that dividends and interest are missing, so the returns are a little too low. The period control has "exact data only", which starts at the latest T in the scope. `tik report` says the same in its notes and lines. The account's health doesn't change: nothing is wrong with its data.

**Speed:** on invented data with a long run of monthly statements, the summary and the chart take under a second and returns by security and year a few seconds.
