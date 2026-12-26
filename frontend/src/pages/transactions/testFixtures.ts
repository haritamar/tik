import type { Transaction, TransactionPage } from "./txApi";

// Builders for the Transactions page's tests: invented values only.

export function tx(id: number, over: Partial<Transaction> = {}): Transaction {
  return {
    id,
    account_id: 1,
    import_id: 1,
    security_id: null,
    value_date: "2026-03-10",
    trade_date: null,
    type: "BUY",
    property_item: null,
    raw_action: "קניה רצף",
    raw_description: null,
    quantity: null,
    price: null,
    price_unit: null,
    currency: "ILS",
    amount_ccy: "-100",
    amount_ils: null,
    fx_rate: null,
    commission: "0",
    custody_fee: "0",
    tax_il: "0",
    tax_foreign: "0",
    external: false,
    manual: false,
    typed: false,
    cost_kind: null,
    counts_on: null,
    corrected: false,
    direction: null,
    flow_ils: null,
    amount_in_ils: "-100",
    paired: false,
    file_name: "report.xls",
    transfer_ref: null,
    notes: null,
    estimate: null,
    ...over,
  };
}

export function txPage(items: Transaction[], over: Partial<TransactionPage> = {}): TransactionPage {
  return {
    items,
    total: items.length,
    page: 1,
    page_size: 50,
    totals: { into: "0", out_of: "0", costs: "0", unvalued: 0, approximate: 0 },
    ...over,
  };
}
