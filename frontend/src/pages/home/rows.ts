import type {
  AccountHealth,
  AccountOut,
  AllocationOut,
  Group,
  SummaryLine,
  SummaryOut,
} from "../../analytics/queries";
import { distinctNotes } from "../dataPage/Notice";

/** A row of the breakdown: a group, an account in it, or a holding in the account. */
export interface BreakdownRow {
  key: string;
  level: 0 | 1 | 2;
  kind: "group" | "account" | "holding" | "total";
  /** A name from the API (an account's or security's own), or null for one the UI names. */
  name: string | null;
  group?: Group;
  accountKind?: AccountOut["account_kind"];
  /** Cash: its currency. */
  cash?: string;
  value: string;
  /** A holding's units and its price per unit (in `priceCurrency`); null for cash. */
  quantity?: string | null;
  price?: string | null;
  priceCurrency?: string;
  share: number | null;
  xirr: number | null;
  /** The account's data as of (the end of its transactions' coverage). */
  asOf?: string | null;
  /** Valued only to this day: marked †. */
  valuedTo?: string | null;
  /** Estimated from its investment track to this day (a pension, after its latest report): marked †. */
  estimatedTo?: string | null;
  /** A group or the total that includes an account valued to an earlier day: marked †. */
  held?: boolean;
  /** A group or the total that includes an account with an estimated stretch: marked †. */
  estimated?: boolean;
  /** Its all-time figures include estimated days, exact from this day. */
  exactFrom?: string | null;
  accountId?: number;
  /** The property itself, beside the cash its manager holds. */
  property?: boolean;
  securityId?: number | null;
  accounts?: number;
  children: BreakdownRow[];
}

/** The last day an account's transactions cover. */
export function dataAsOf(health: AccountHealth | undefined): string | null {
  const ends = (health?.segments ?? []).map((w) => w.end).sort();
  return ends.at(-1) ?? null;
}

function holdingRows(allocation: AllocationOut | undefined, accountId: number): BreakdownRow[] {
  const all = (allocation?.holdings ?? []).filter((h) => h.account_id === accountId);
  // A property that is its account's one holding: the account's row says it all. Beside the cash
  // its manager holds, both are listed.
  const holdings = all.length === 1 && all[0]?.is_property ? [] : all;
  // Largest first; values are compared by their weight (a float), never as money.
  return [...holdings]
    .sort((a, b) => (b.weight ?? 0) - (a.weight ?? 0))
    .map((h) => ({
      key: `holding-${String(accountId)}-${h.is_property ? "property" : String(h.security_id ?? `cash-${h.currency}`)}`,
      level: 2,
      kind: "holding",
      name: null,
      ...(h.is_property ? { property: true } : h.security_id === null ? { cash: h.currency } : {}),
      securityId: h.security_id,
      accountId,
      value: h.value,
      quantity: h.quantity,
      price: h.price,
      priceCurrency: h.currency,
      share: h.weight,
      xirr: null,
      children: [],
    }));
}

function accountRow(
  line: SummaryLine,
  level: 0 | 1,
  accounts: Map<number, AccountOut>,
  health: Map<number, AccountHealth>,
  allocation: AllocationOut | undefined,
): BreakdownRow {
  const id = line.account_id ?? 0;
  const account = accounts.get(id);
  return {
    key: `account-${String(id)}`,
    level,
    kind: "account",
    name: account?.display_name ?? line.name,
    ...(account ? { accountKind: account.account_kind } : {}),
    value: line.value,
    share: line.share,
    xirr: line.nominal.rate,
    asOf: line.valued_to ?? dataAsOf(health.get(id)),
    valuedTo: line.valued_to,
    estimatedTo: line.estimate?.to ?? null,
    exactFrom: line.exact_from ?? null,
    accountId: id,
    children: holdingRows(allocation, id).map((h) => ({ ...h, level: (level + 1) as 1 | 2 })),
  };
}

/**
 * Groups → accounts → holdings, then the total. Groups show only when the accounts span both
 * (the summary's group totals); otherwise accounts are the top level.
 */
export function buildBreakdown({
  summary,
  accounts,
  health,
  allocation,
}: {
  summary: SummaryOut;
  accounts: readonly AccountOut[];
  health: readonly AccountHealth[];
  allocation?: AllocationOut | undefined;
}): BreakdownRow[] {
  const byId = new Map(accounts.map((a) => [a.id, a]));
  const healthById = new Map(health.map((h) => [h.account_id, h]));
  const rows: BreakdownRow[] = [];
  const groups = summary.group_totals.filter((g) => g.group !== null);
  if (groups.length > 0) {
    for (const g of groups) {
      const members = summary.lines.filter((l) => l.group === g.group);
      rows.push({
        key: `group-${String(g.group)}`,
        level: 0,
        kind: "group",
        name: null,
        ...(g.group ? { group: g.group } : {}),
        value: g.value,
        share: g.share,
        xirr: g.nominal.rate,
        held: members.some((m) => m.valued_to !== null && !m.estimate),
        estimated: members.some((m) => m.estimate),
        exactFrom: g.exact_from ?? null,
        accounts: members.length,
        children: members.map((l) => accountRow(l, 1, byId, healthById, allocation)),
      });
    }
  } else {
    rows.push(...summary.lines.map((l) => accountRow(l, 0, byId, healthById, allocation)));
  }
  if (summary.total) {
    rows.push({
      key: "total",
      level: 0,
      kind: "total",
      name: null,
      value: summary.total.value,
      share: summary.total.share,
      xirr: summary.total.nominal.rate,
      held: summary.lines.some((l) => l.valued_to !== null && !l.estimate),
      estimated: summary.lines.some((l) => l.estimate),
      exactFrom: summary.total.exact_from ?? null,
      children: [],
    });
  }
  return rows;
}

/** The rows to show, given which are open: each open row is followed by its children. */
export function visibleRows(
  rows: readonly BreakdownRow[],
  open: ReadonlySet<string>,
): BreakdownRow[] {
  const out: BreakdownRow[] = [];
  for (const row of rows) {
    out.push(row);
    if (row.children.length > 0 && open.has(row.key)) out.push(...visibleRows(row.children, open));
  }
  return out;
}

/**
 * Accounts computed to an earlier date than the summary's end (marked †). An account estimated
 * from its track isn't one: it says "estimated to <month>" instead.
 */
export function heldAccounts(summary: SummaryOut): SummaryLine[] {
  return summary.lines.filter(
    (l) => l.valued_to !== null && l.valued_to < summary.end && !l.estimate,
  );
}

/** Negative cash in an account: its margin loan, what a property's manager is owed, or a
 * property's mortgage (net worth counts all of them). */
export function marginLoans(allocation: AllocationOut | undefined) {
  return (allocation?.holdings ?? []).filter(
    (h) => h.security_id === null && h.value.startsWith("-"),
  );
}

/** The wording of a loan line: a mortgage is a mortgage, not a margin loan nor the manager's. */
export function loanKey(
  loan: ReturnType<typeof marginLoans>[number],
  properties: ReadonlySet<number>,
): "home.mortgage" | "home.sellerOwed" | "home.managerOwed" | "home.margin" {
  if (loan.is_owed_to_seller) return "home.sellerOwed";
  if (loan.is_mortgage) return "home.mortgage";
  return properties.has(loan.account_id) ? "home.managerOwed" : "home.margin";
}

/** The codes of the notes an account's summary line carries that the UI words (the others say
 * what a † or an "estimated to" mark already says). */
const SUMMARY_NOTE_CODES: ReadonlySet<string> = new Set([
  "estimated_dates",
  "estimated_dates_one_day",
  "unreported_period",
  "fund_restated",
  "history_from",
  "history_from_price",
  "history_from_rate",
  "history_from_no_rate",
  "no_rate_before",
  "no_rate_at_all",
  "estimated_history",
  "estimated_prices_large",
  "statements_gap",
  "statement_unpriced",
  "statement_no_rate",
  "statement_no_rate_at_all",
  "statements_wait_for_answer",
]);

function withoutAccount(params: SummaryLine["notes"][number]["params"]) {
  return Object.fromEntries(Object.entries(params).filter(([key]) => key !== "account"));
}

/** What each account's figures include that a reader should know: transfers on an estimated
 * date, a period with no report, a restated balance. */
export function accountNotes(
  summary: SummaryOut,
  accounts: readonly AccountOut[],
): { key: string; account: string; note: SummaryLine["notes"][number] }[] {
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  return summary.lines.flatMap((line) =>
    distinctNotes(line.notes)
      .filter((n) => SUMMARY_NOTE_CODES.has(n.code))
      .map((note, i) => ({
        key: `${String(line.account_id)}-${note.code}-${String(i)}`,
        account: (line.account_id === null ? undefined : names.get(line.account_id)) ?? line.name,
        // The row starts with the account's name: the note doesn't say it again.
        note: { ...note, params: withoutAccount(note.params) },
      })),
  );
}
