### Otsar Ha-Hayal: yearly mortgage statement (PDF, `importers/otsar_mortgage.py`, #30)

The bank's yearly statement of a person's mortgages (משכנתאות): one page, with a table that has a column per loan. One parser reads both layouts.

- **What a loan's column has:** its number and end date; the payment of each month and their total; what the year's payments were made of (principal, indexation of the principal, interest, indexation of the interest, other payments, early repayment fees, late interest) and their total; and the balance on 31 December (principal, indexation, arrears, late interest) and its total.
- **Read by place, not by line.** Text extraction gives the older layout column by column and the newer one row by row, and an empty cell can be blank, so a line alone doesn't say which loan a number belongs to. The parser takes each piece of text with its place on the page (`ReportFile.pdf_pieces`): a row is the pieces at the height of its label, and a number belongs to the loan whose column it is under. A loan's number is printed over two lines.
- **What the layouts differ in:** the wording of some labels (`מספר הלוואה` / `מס' הלוואה`, `סה"כ תשלומי לווה` / `סה"כ תשלומים לווה`, `קרן ההלוואה` / `קרן הלוואה`), the order of the pieces, and empty cells (blank, or a lone point).
- **Detection by structure:** the labels of the header, the parts and the balance on one page, never the file's name.
- **Checks, each of which fails the file:** the months add up to their total, the parts to theirs, the two totals are the same, the balance's parts add up to the balance, the balance is of the last day of the payments' year, every loan has a whole number, listed once, and no amount is negative. A number in a row that tik doesn't read (grants, help with the payments, arrears of an earlier year), or under no loan, fails too: what it would mean isn't known.
- **What comes out:** for each month with a payment, a row of the property, `CASH_DEPOSIT` with the item `mortgage_payment` and the loan's number. The statement gives the month and not the day, so the row is dated the 15th. And for each loan, the year's parts and balance (`loan_years`, docs/plan/03-data-model.md).
- **The monthly split isn't in it:** only the year's interest is known from this file.

The parser isn't offered on import yet: a release that can read these rows goes out before one that writes them.
