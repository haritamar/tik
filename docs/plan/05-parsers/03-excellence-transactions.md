### Excellence: transactions

- **Detect:** sheet `תנועות היסטוריות`.
- **Metadata rows:** `חשבון: <number>`, `תאריך נכונות הנתונים`, `תאריכים הנכללים בתקופה: DD/MM/YYYY עד DD/MM/YYYY`.
- **Columns:** שם נייר, מספר נייר, פעולה, תאריך הזנה, תאריך נכונות, כמות, שער, שער המרה, סכום מס בחו"ל, סכום מס ישראל, אחוז מס, שווי כולל, שווי כולל בשקלים, עמלה.
- **All amounts are positive,** except interest reversals and the cancelling settlement pairs below. The sign comes from the action type.
- **value\_date = `תאריך נכונות`.**
- **Actions seen:** `ק/רצף` → BUY. `העברה` (security number `-`) → CASH\_DEPOSIT. `ריבית` on the cash-sweep security 9999905 (`פחק בבנק`) → INTEREST, Israeli tax in its own column; a negative `ריבית` row (tax negative too) reverses an earlier one and is stored as negative interest. Foreign: `ק/חול` → BUY, `מ/חול` → SELL, `קניה` on a currency instrument → FX\_CONVERSION, `מש/המר` and `הפ/המר` → FX\_CONVERSION, `מש/עמל` off a trade day → FEE\_OTHER, `מש/ריב` (debit interest, "ריבית חובה") → FEE\_OTHER.
- **Foreign activity:** a foreign fund trade (`ק/חול` buys, `מ/חול` sells, total = quantity × price in the fund's currency, major units; commission in that currency) is settled on the same day, per currency, by rows on that currency's instruments:
  - cash legs (משיכה out, הפקדה in) that sum to the day's purchase costs and sale proceeds in that currency (to the cent per trade);
  - pairs that cancel, per instrument: liabilities (`התחיבות`), "תש." and "תק." instruments and receivables ("לקבל");
  - FX fee rows (`מש/עמל` on "ע.מטח<fund>"), the trades' commissions charged from the currency cash, which must equal the day's commissions in that currency exactly.

  These rows carry no cash of their own: they are checked and folded into the raw row of the day's first trade in that currency (fees under `commission<i>.`, the rest under `settlement<i>.`). Counting the fee rows as fees would charge the commission twice.
  - **Currency instruments** are recognised by the shape of their name: it starts with "דולר " or "דולר $", "התחיבות", "יורו" (not followed by a Hebrew letter), "$ לקבל", "ע.מטח" or "B XXX/ILS". A shekel security whose name merely contains a currency word ("קרן כספית דולרית", "יורוקום") stays a security. Rows priced at their own FX rate are currency rows whatever their name.
  - **Currency of each row:** an instrument's name gives it ("דולר", "$" → USD; "יורו", "EUR/ILS" → EUR). Instruments without one (the trade itself, FX fees, conversions, debit interest) take the currency of that day's named rows whose rate is within 1% of theirs; else, for a trade, the currency of a named instrument carrying the fund's symbol ("XYZ LN" and "דולר $XYZ L"), unless the rates clearly point to another currency; else the currency whose named rates within a month are clearly the closest (within 3%, and less than half as far as any other). Otherwise the parse fails.
  - **Buying a currency** (`קניה` on "דולר ארהב" or "B EUR/ILS"): FX\_CONVERSION, two legs, shekels out and the currency in, signed when parsed.
  - **Converting one currency into another:** `מש/המר` (out) and `הפ/המר` (in) on one day, on a "USD/S EUR" instrument: FX\_CONVERSION, two legs; both take the outgoing side's ILS value so that they cancel (the two sides may differ by an agora; more than 0.5% fails).
  - **Rate 1:** some days' currency rows carry 1 in `שער המרה`; then total and `שווי כולל בשקלים` are both in shekels, the amount is the quantity and the rate is the ILS value / quantity.
  - **A trade without settlement rows** takes its cash from the currency balance, with a warning: the currency may have been bought days earlier, and the export can leave that purchase out (the monthly statement shows it). It can be added back as a manual correction (see Manual history). tik doesn't assume shekels converted at the trade's rate.
  - Currency rows for buying a currency and for the fee must have total = amount (or = the ILS value when the rate is 1), otherwise the parse fails; that keeps a fund trade priced at the FX rate by chance from being taken for cash.
  - Any other foreign-currency row fails loudly: a foreign row that is neither a trade nor on a currency instrument, settlement rows in a currency without a trade that day, or a conversion that isn't one row out and one in. A currency `משיכה` or `הפקדה` on a day without a trade stays UNKNOWN (it might be a real withdrawal).
  - Foreign amounts get their ILS value as amount × the row's rate. Foreign dividends are not supported yet.
- **Tax-shield bookkeeping** (`מס עתידי`, `מגן מס`, `איפוס מגן מס` instruments, הפקדה/משיכה only): deposits and withdrawals that net to exactly zero over the account's history and move no cash. They are skipped, with a warning, and a second warning when a file's rows don't net to zero (one file may cut a pair in two). A conversion leg (signed when parsed) mapped to anything but FX\_CONVERSION fails loudly.
- **The cash-sweep security (9999905) is cash,** not a holding.
- Actions not supported yet (dividends, a withdrawal) arrive as UNKNOWN and are handled on the mapping screen, or fail loudly when they are foreign-currency rows outside the patterns above.
- cash\_model = inside. Exports are capped at 3 months, so importing several consecutive files is the normal case.
