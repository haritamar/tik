### Excellence: end-of-day portfolio (preferred holdings report)

- **Detect:** sheet `תיק סוף יום`. Same metadata rows as the other Excellence reports (`חשבון:`, `תאריך נכונות הנתונים`).
- **Columns:** שם נייר, מספר נייר, כמות בתיק, מחיר ממוצע, שער בסיס, רווח / הפסד לא ממומש, ערך, תאריך פעולה אחרונה, כמות מושאלת.
- **`ערך` is in each line's own currency:**
  - a shekel fund's value is quantity × `שער בסיס` / 100 (agorot);
  - a foreign fund's value is quantity × price in its currency (USD), with no ILS value in the file;
  - cash lines have value = quantity: `יתרת מזומן שקלי` is ILS cash, a currency instrument such as `דולר ארהב` is cash in that currency, and a cash-sweep (9999905) line is ILS cash.
- **Classification:**
  - A line is cash only when its value equals its quantity and its price doesn't explain the value. A fund's value is exactly quantity × price (or / 100), and a cash line's isn't. So a fund whose name mentions "$" or "דולר" and whose price is 1 stays a fund.
  - The unit (agorot or major) is decided by exact equality, falling back to a 0.5% relative tolerance with no absolute floor, so a tiny position can't match both forms.
  - Cash lines are summed per currency, and a security listed twice fails.
- **Cash is reported**, unlike `יתרות מקוונות`: it becomes reported cash snapshots per currency.
- The positions equal the online-balances report's of the same day. The reported cash is needed as the anchor, since transaction exports rarely cover the account's whole history.
- A line that matches none of these patterns fails loudly. A foreign fund's currency is left unset with a warning and filled in from its transactions.
- **Export instructions recommend this report for Excellence.** `יתרות מקוונות` stays supported.
