### Spark: holdings

- **Detect:** header includes `עלות FIFO בוקר`.
- **Columns:** שם נייר, מספר נייר, סימבול, סוג נייר, מטבע, כמות נוכחית, שער, שווי נוכחי, עלות, מחיר ממוצע, אחוז אחזקה.
- **No cash row.** Cash = the last running balance in the transactions file. Sanity check: Σ אחוז אחזקה < 100%.
