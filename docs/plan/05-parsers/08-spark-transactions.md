### Spark: transactions

- **Detect:** sheet `Sheet 1`, header in the first row, including `יתרה שקלית` and `אומדן מס רווחי הון`.
- **No account number and no period.** Account assignment happens during import.
- **Columns:** תאריך, סוג פעולה, שם נייר, מס' נייר / סימבול, כמות, שער ביצוע, מטבע, עמלת פעולה, עמלות נלוות, תמורה במט"ח, תמורה בשקלים, יתרה שקלית, אומדן מס רווחי הון.
- **Order:** newest first. Keep file\_row\_index and reverse to chronological.
- **`תמורה בשקלים` is signed and includes commission.** Example: 10 units at 12,340 agorot with a 2.50 fee → −1,236.50.
- **Security number 900 = cash.**
- **Actions seen:** `קניה רצף` → BUY. `העברה מזומן בשח` → CASH\_DEPOSIT if positive, CASH\_WITHDRAWAL if negative, except a negative one whose description contains `דמי ניהול` → FEE\_MGMT (a management fee booked as a transfer). `דמי טפול מזומן בשח` → FEE\_ACCOUNT. `דמי ניהול מזומן בשח` → FEE\_MGMT. `שונות מזומן בשח` whose description contains `דמי ניהול` → FEE\_MGMT, or `מבצע` → FEE\_OTHER (a promotion credited and taken back the same day: a fee and its refund); otherwise UNKNOWN. `ריבית בניע` → INTEREST (interest on the cash sweep 9999905, which is cash, not a holding). `הטבה` with a security → BUY (units bought with cash under a promotion: cash out, units in). The cash sweep in a Spark holdings report fails loudly (not supported yet).
- **Descriptions vary** (spelling variants, month formats). A regex on `דמי ניהול` is enough.
- **`יתרה שקלית` is a running balance.** Check: balance\[i\] = balance\[i−1\] + amount\[i\]. Same-day order in the file can be inconsistent, so the check searches for an intra-day order that satisfies the chain.
- cash\_model = inside. Exports are per calendar year.
