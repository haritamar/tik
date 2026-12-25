### Otsar Ha-Hayal: mortgage statements and notices (PDF, `importers/otsar_mortgage*.py`, #30)

#### The yearly statement (`otsar_mortgage.py`)

The bank's yearly statement of a person's mortgages (משכנתאות): one page, with a table that has a column per loan. One parser reads both layouts.

- **What a loan's column has:** its number and end date; the payment of each month and their total; what the year's payments were made of (principal, indexation of the principal, interest, indexation of the interest, other payments, early repayment fees, late interest) and their total; and the balance on 31 December (principal, indexation, arrears, late interest) and its total.
- **Read by place, not by line.** Text extraction gives the older layout column by column and the newer one row by row, and an empty cell can be blank, so a line alone doesn't say which loan a number belongs to. The parser takes each piece of text with its place on the page (`ReportFile.pdf_pieces`): a row is the pieces at the height of its label, and a number belongs to the loan whose column it is under. A loan's number is printed over two lines.
- **What the layouts differ in:** the wording of some labels (`מספר הלוואה` / `מס' הלוואה`, `סה"כ תשלומי לווה` / `סה"כ תשלומים לווה`, `קרן ההלוואה` / `קרן הלוואה`), the order of the pieces, and empty cells (blank, or a lone point).
- **Detection by structure:** the labels of the header, the parts and the balance on one page, never the file's name.
- **Checks, each of which fails the file:** the months add up to their total, the parts to theirs, the two totals are the same, the balance's parts add up to the balance, the balance is of the last day of the payments' year, every loan has a whole number, listed once, and no amount is negative. A number in a row that tik doesn't read (grants, help with the payments, arrears of an earlier year), or under no loan, fails too: what it would mean isn't known.
- **What comes out:** for each month with a payment, a row of the property, `CASH_DEPOSIT` with the item `mortgage_payment` and the loan's number. The statement gives the month and not the day, so the row is dated the 15th. And for each loan, the year's parts and balance (`loan_years`, docs/plan/03-data-model.md).
- **The monthly split isn't in it:** only the year's interest is known from this file.

#### The monthly notice (`otsar_mortgage_notice.py`)

The bank's monthly notice of fees and interest (הודעה בגין סיכום עמלות וריביות חודשי): one page, for a bank account and not for a loan.

- **What it has:** the month, the bank account's number, and four sums: the account's own fees and interest, and the housing loans' fees and interest (`ריביות בגין הלוואות לדיור`). Only the last two are the property's; the first two belong to the bank account and are never read as the mortgage's. A table below splits the interest by kind, with a total.
- **Read by place,** like the statement: the amount is the number on its label's row.
- **Checks, each of which fails the file:** a whole month, one month in a file, an account number, both sums there, and the interest equal to the table's total.
- **What comes out:** the month's interest and fees (`loan_notices`), and no row: the payment itself is on the yearly statement. It doesn't name a loan, so one notice is all of the account's loans together, and it doesn't split indexation from the interest.
- **A mortgage paid from two bank accounts** has two notices a month, which add up; the import says what another account's has, saved or still waiting (a waiting correction instead of the saved one). That only informs: one that came after a file was approved doesn't refuse it, so approving both together saves both. A month that has one account's and not the other's, which has notices before and after it, counts as missing (docs/plan/10-analytics.md); one account's ending where another's begin is the mortgage moving. One of the same account with another amount replaces the saved one, and says so, naming the interest, the fees or both, whichever changed.
- **A notice with no interest and no fees on a mortgage** (of a bank account that pays none) is refused (`notice_without_mortgage`): kept, it would say that the month cost nothing.

#### Another bank's

tik reads only this bank's files. What another bank's statement or notice says can come from an AI assistant that reads it (#419, docs/plan/21-connector-for-ai-assistants.md, "A property's mortgage"): `importers/added_mortgage.py` gives the same loans, payments and notices, through the same checks. This bank's own file always replaces it.

#### Which property

Neither file names a property. tik asks once: "Which property is this?", with the portfolio's properties to pick from, and never makes one. After that a statement is known by its loans' numbers and a notice by its bank account's number, from the files already saved; an answer also settles the other files waiting with the same number, and changing it moves those it settled. A loan that is on another property's statement too, saved or waiting (one year answered as one property's and another year as another's), is warned about by its number and that property's name (`mortgage_loan_elsewhere`): both would owe it. It is a warning and not a refusal, as a loan can move with its owner to another property. A portfolio with no property gets an error that says to add it first (`property_not_added`).
