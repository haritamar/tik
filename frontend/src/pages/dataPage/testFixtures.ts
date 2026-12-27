import type {
  Account,
  AccountHealth,
  AddedMortgage,
  AddedSale,
  AddedValue,
  Import,
} from "./dataApi";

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
    sent_by: null,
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
      file_rows: [],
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

type Batch = NonNullable<NonNullable<Import["preview"]>["added"]>;
type BatchRow = Batch["rows"][number];
type BatchAlike = BatchRow["alike"][number];

/** A row of rows an assistant prepared: a plain buy of a made-up security. */
export function addedRow(number: number, over: Partial<BatchRow> = {}): BatchRow {
  return {
    number,
    day: "2026-02-03",
    action: "buy",
    security: "7000",
    name: "Invented Fund",
    quantity: "10",
    price: "5.5",
    amount: "55",
    currency: "ILS",
    fee: null,
    tax: null,
    through: null,
    note: null,
    source_text: `line ${String(number)} of the statement`,
    unclear: [],
    left_out: false,
    counts_as: "history",
    alike: [],
    different: [],
    same_as: null,
    same_gone: false,
    ...over,
  };
}

/** A movement a row may be the same as. */
export function alike(key: string, over: Partial<BatchAlike> = {}): BatchAlike {
  return {
    key,
    where: "saved",
    source: "bank-statement.xlsx",
    number: null,
    day: "2026-02-04",
    type: "BUY",
    raw_action: "buy",
    security: "Invented Fund",
    quantity: "10",
    amount: "55",
    currency: "ILS",
    property_item: null,
    ...over,
  };
}

/** What an assistant sent, as the preview shows it. */
export function addedBatch(over: Partial<Batch> = {}): Batch {
  const rows = over.rows ?? [addedRow(1), addedRow(2, { day: "2026-02-10" })];
  return {
    assistant: "Helper",
    source: "Broker statement, email of 03/02",
    document_from: null,
    document_to: null,
    rows_seen: null,
    rows_sent: rows.length,
    rows_left_out: rows.filter((r) => r.left_out).length,
    rows,
    totals: [],
    totals_key: null,
    totals_confirmed: false,
    ...over,
  };
}

/** A property's values that an assistant prepared, waiting on Data. */
export function stagedValues(
  values: Partial<AddedValue>[],
  preview: Partial<NonNullable<Import["preview"]>> = {},
): Import {
  return stagedBatch(
    null,
    { id: 22, institution: "manual", file_name: "values.json" },
    {
      diff: null,
      values: {
        assistant: "Helper",
        source: "Appraisal for the bank",
        values: values.map((v, i) => ({
          number: i + 1,
          day: "2026-02-03",
          month_only: false,
          kind: "appraisal",
          currency: "ILS",
          amount: "1500000",
          source_text: null,
          unclear: [],
          left_out: false,
          there: null,
          ...v,
        })),
      },
      ...preview,
    },
  );
}

type Sales = NonNullable<NonNullable<Import["preview"]>["sales"]>;

/** Sales of similar homes that an assistant prepared, waiting on Data, with tik's estimate. */
export function stagedSales(
  sales: Partial<AddedSale>[],
  over: Partial<Sales> = {},
  preview: Partial<NonNullable<Import["preview"]>> = {},
): Import {
  const all = sales.map((s, i) => ({
    number: i + 1,
    day: "2026-02-03",
    area_sqm: "70",
    price: "1400000",
    share: null,
    rooms: null,
    floor: null,
    built: null,
    kind: null,
    land_parcel: null,
    source_text: null,
    unclear: [],
    left_out: false,
    ...s,
  }));
  const counted = all.filter((s) => !s.left_out && s.unclear.length === 0);
  return stagedBatch(
    null,
    { id: 23, institution: "manual", file_name: "sales.json" },
    {
      diff: null,
      sales: {
        assistant: "Helper",
        source: "List of sales",
        currency: "ILS",
        area_sqm: "70",
        land_parcel: null,
        sales: all,
        counted: counted.map((s) => s.number),
        comparison: {
          day: "2026-05-01",
          basis: "flat",
          index_day: null,
          sales: counted.map((s) => ({
            whole: s.price ?? "0",
            price: s.price ?? "0",
            per_sqm: "20000",
          })),
          checks: [],
          amount: "1540000",
          low: "1463000",
          high: "1617000",
          enough: 3,
        },
        asked_of: "these",
        agreed: [],
        ...over,
      },
      ...preview,
    },
  );
}

/** A batch waiting on Data: its account is known, and it has no period unless it gives `covers`. */
export function stagedBatch(
  added: Batch | null,
  over: Partial<Import> = {},
  preview: Partial<NonNullable<Import["preview"]>> = {},
): Import {
  return staged(
    {
      id: 21,
      file_name: "added-0123456789ab.json",
      institution: "excellence",
      period_from: null,
      period_to: null,
      period_source: null,
      ...over,
    },
    { added, ready: false, blockers: [], ...preview },
  );
}

/** A mortgage's document that an assistant prepared, waiting on Data: a yearly statement, or with
 * `over` a notice. */
export function stagedMortgage(
  over: Partial<AddedMortgage> = {},
  preview: Partial<NonNullable<Import["preview"]>> = {},
): Import {
  const figure = (name: string, amount: string | null, source_text: string | null = null) => ({
    name,
    amount,
    source_text,
    unclear: amount === null,
  });
  return stagedBatch(
    null,
    {
      id: 24,
      institution: "manual",
      file_name: "mortgage.json",
      period_from: "2025-01-01",
      period_to: "2025-12-31",
      period_source: "file",
    },
    {
      diff: null,
      ready: true,
      mortgage: {
        assistant: "Helper",
        source: "Mortgage statement of 2025",
        year: 2025,
        loans: [
          {
            number: "12-345-6",
            figures: [
              figure("month_1", "1500", "January 1,500.00"),
              figure("paid", "1500"),
              figure("principal", "1000"),
              figure("parts", "1500"),
              figure("owed", "90000", "Balance 90,000.00"),
            ],
          },
        ],
        month: null,
        bank_account: null,
        figures: [],
        ...over,
      },
      ...preview,
    },
  );
}
