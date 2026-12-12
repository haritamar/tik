### Kraken: Ledgers (CSV inside a zip)

- **Detect:** header `txid,refid,time,type,subtype,aclass,subclass,asset,wallet,amount,fee,balance,amountusd,feeusd,balanceusd,feecurrency`.
- **Unique key:** txid. Plain upsert.
- **Time:** UTC. value\_date = the date in Asia/Jerusalem.
- **Assets:** `USD.HOLD` = USD cash. `FEE` = fee credits, ignore (zero value). Normalize legacy names (`XXBT` → BTC, `XETH` → ETH, `ZUSD` → USD).
- **Types:** `deposit` on USD.HOLD → CASH\_DEPOSIT, amount is gross and fee is the deposit fee. `spend` + `receive` sharing a refid → one CRYPTO\_BUY: quantity = receive.amount − receive.fee, cost = |spend.amount| + spend.fee. `earn` with subtype `reward` → STAKING\_REWARD, net of fee. `earn` with subtype `autoallocation` → INTERNAL\_TRANSFER: a move between the account's own spot and earn wallets, a pair per refid that nets to zero; not income and not a flow. `withdrawal`, `trade` and `transfer` are not supported yet; they arrive as UNKNOWN.
- **`balance` is a running balance per asset.** Same chain check as Spark.
- **No account number.** One Kraken account per portfolio, chosen on first import.
- **The monthly account statement (PDF)** is not needed. No parser in v1.
