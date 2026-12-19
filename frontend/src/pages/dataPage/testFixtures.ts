import type { Account, AccountHealth, Import } from "./dataApi";

// Builders for the Data page's tests: invented values only.

type Preview = NonNullable<Import["preview"]>;
type Diff = NonNullable<Preview["diff"]>;

export function diff(over: Partial<Diff> = {}): Diff {
  return {
    added: 3,
    removed: 0,
    changed: 0,
    refreshed: 0,
    unchanged: 10,
    existing_in_window: 10,
    warning: false,
    added_rows: [],
    removed_rows: [],
    changed_rows: [],
    ...over,
  };
}

export function staged(over: Partial<Import> = {}, preview: Partial<Preview> = {}): Import {
  return {
    id: 1,
    file_name: "report.xlsx",
    institution: "excellence",
    report_kind: "transactions",
    status: "staged",
    imported_at: "2026-11-01T10:00:00Z",
    account_id: 7,
    period_from: "2026-01-01",
    period_to: "2026-03-31",
    period_source: "file",
    period_basis: null,
    as_of: null,
    as_of_source: null,
    rows: 13,
    preview_outdated: false,
    in_run: false,
    error: null,
    preview: {
      account_question: null,
      unknown_actions: [],
      estimated_rows: [],
      warnings: [],
      conflicts: [],
      blockers: [],
      diff: diff(),
      holdings_new: 0,
      holdings_replaced: 0,
      ready: true,
      token: "seen",
      ...preview,
    },
    ...over,
  };
}

export function account(id: number, over: Partial<Account> = {}): Account {
  return {
    id,
    institution: "otsar",
    external_account_no: null,
    display_name: `Account ${String(id)}`,
    account_kind: "bank_securities",
    is_ira: false,
    cash_model: "outside",
    base_currency: "ILS",
    group: "investments",
    group_is_default: true,
    cadence: "monthly",
    cadence_is_default: true,
    fetchable: false,
    has_transactions: true,
    auto_save_fetches: null,
    ...over,
  };
}

export function health(id: number, over: Partial<AccountHealth> = {}): AccountHealth {
  return {
    account_id: id,
    label: "",
    status: "ok",
    segments: [{ start: "2025-01-01", end: "2026-10-31" }],
    start: "2025-01-01",
    anchor: "2026-10-31",
    missing: [],
    notes: [],
    messages: [],
    data_as_of: "2026-10-31",
    cadence: "monthly",
    cadence_is_default: true,
    due_through: "2026-11-30",
    due_by: "2026-12-10",
    stale: false,
    closed: false,
    held_imports: 0,
    estimate: null,
    ...over,
  };
}
