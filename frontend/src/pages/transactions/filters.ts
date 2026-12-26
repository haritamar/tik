import type { components } from "../../api/schema";

// The Transactions page's filters: their state, the request they make, and the chips that
// show (and remove) each one. Pure, so the page and its tests share one definition.

export type TransactionType = components["schemas"]["TransactionType"];

export type PropertyItem = components["schemas"]["PropertyItem"];

/** What a property's rows are. Such a row is labelled and filtered by this, never by its type,
 * which only says how it counts: rent is no dividend. */
export const PROPERTY_ITEMS: readonly PropertyItem[] = [
  "rent",
  "management_fee",
  "repair",
  "insurance",
  "property_tax",
  "income_tax",
  "income_tax_refund",
  "accounting",
  "other_cost",
  "improvement",
  "purchase_costs",
  "purchase_payment",
  "mortgage_payment",
  "withdrawal",
  "deposit",
];

export type RowKind = TransactionType | PropertyItem;

export function isPropertyItem(kind: RowKind): kind is PropertyItem {
  return (PROPERTY_ITEMS as readonly RowKind[]).includes(kind);
}

/** The i18n key of what a row is. */
export function kindLabel(kind: RowKind): string {
  return isPropertyItem(kind) ? `data.propertyItems.${kind}` : `data.types.${kind}`;
}

/** Every type a committed row can have (UNKNOWN never is: it holds the file back). */
export const TYPES: readonly TransactionType[] = [
  "BUY",
  "SELL",
  "CASH_DEPOSIT",
  "CASH_WITHDRAWAL",
  "SECURITY_TRANSFER_IN",
  "SECURITY_TRANSFER_OUT",
  "DIVIDEND",
  "INTEREST",
  "STAKING_REWARD",
  "FEE_MGMT",
  "FEE_ACCOUNT",
  "FEE_CUSTODY",
  "FEE_OTHER",
  "TAX",
  "TAX_REFUND",
  "CRYPTO_BUY",
  "INTERNAL_TRANSFER",
  "FX_CONVERSION",
  "FUND_RETURN",
  "INSURANCE",
];

export const PRESETS = ["all", "thisMonth", "lastMonth", "thisYear", "custom"] as const;
export type Preset = (typeof PRESETS)[number];

export interface Filters {
  q: string;
  accountId: number | null;
  type: RowKind | null;
  securityId: number | null;
  preset: Preset;
  /** The custom range, ISO dates ("" when open). */
  from: string;
  to: string;
  /** Only money into or out of the portfolio. */
  external: boolean;
}

export const NO_FILTERS: Filters = {
  q: "",
  accountId: null,
  type: null,
  securityId: null,
  preset: "all",
  from: "",
  to: "",
  external: false,
};

export type Order = "desc" | "asc";

function iso(year: number, month: number, day: number): string {
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

/** Today in the browser's time zone, as an ISO date. */
export function todayIso(now: Date = new Date()): string {
  return iso(now.getFullYear(), now.getMonth() + 1, now.getDate());
}

/** The dates a preset stands for, given today (ISO). An open end is "". */
export function presetRange(filters: Filters, today: string): { from: string; to: string } {
  const [year, month] = today.split("-").map(Number) as [number, number];
  switch (filters.preset) {
    case "all":
      return { from: "", to: "" };
    case "thisMonth":
      return { from: iso(year, month, 1), to: today };
    case "lastMonth": {
      const [y, m] = month === 1 ? [year - 1, 12] : [year, month - 1];
      // Day 0 of this month is the last day of the previous one.
      const last = new Date(Date.UTC(year, month - 1, 0)).getUTCDate();
      return { from: iso(y, m, 1), to: iso(y, m, last) };
    }
    case "thisYear":
      return { from: iso(year, 1, 1), to: today };
    case "custom":
      return { from: filters.from, to: filters.to };
  }
}

/** A custom range whose start is after its end: the request would be refused. */
export function badRange(filters: Filters): boolean {
  return filters.preset === "custom" && !!filters.from && !!filters.to && filters.from > filters.to;
}

export interface Query {
  account_id?: number;
  security_id?: number;
  type?: TransactionType[];
  property_item?: PropertyItem[];
  from?: string;
  to?: string;
  q?: string;
  external?: boolean;
  order: Order;
  page: number;
  page_size: number;
}

export const PAGE_SIZE = 50;

/** The request for one page of the filtered rows. */
export function toQuery(filters: Filters, today: string, order: Order, page: number): Query {
  const query: Query = { order, page, page_size: PAGE_SIZE };
  const { from, to } = presetRange(filters, today);
  if (filters.accountId !== null) query.account_id = filters.accountId;
  if (filters.securityId !== null) query.security_id = filters.securityId;
  if (filters.type) {
    if (isPropertyItem(filters.type)) query.property_item = [filters.type];
    else query.type = [filters.type];
  }
  if (from) query.from = from;
  if (to) query.to = to;
  if (filters.q.trim()) query.q = filters.q.trim();
  if (filters.external) query.external = true;
  return query;
}

export type ChipKind =
  "q" | "account" | "type" | "security" | "preset" | "from" | "to" | "external";

/** The filters in effect, in the order the chips show them; each removes one. */
export function activeFilters(filters: Filters): ChipKind[] {
  const out: ChipKind[] = [];
  if (filters.q.trim()) out.push("q");
  if (filters.accountId !== null) out.push("account");
  if (filters.type) out.push("type");
  if (filters.securityId !== null) out.push("security");
  if (filters.preset !== "all" && filters.preset !== "custom") out.push("preset");
  if (filters.preset === "custom" && filters.from) out.push("from");
  if (filters.preset === "custom" && filters.to) out.push("to");
  if (filters.external) out.push("external");
  return out;
}

/** The filters without one of them. */
export function withoutFilter(filters: Filters, kind: ChipKind): Filters {
  switch (kind) {
    case "q":
      return { ...filters, q: "" };
    case "account":
      return { ...filters, accountId: null };
    case "type":
      return { ...filters, type: null };
    case "security":
      return { ...filters, securityId: null };
    case "preset":
      return { ...filters, preset: "all" };
    case "from":
      return { ...filters, from: "" };
    case "to":
      return { ...filters, to: "" };
    case "external":
      return { ...filters, external: false };
  }
}

/** A decimal string is zero (no arithmetic: the API's strings are only compared as text). */
export function isZero(value: string | null | undefined): boolean {
  return value == null || /^[-+]?0*(\.0*)?$/.test(value);
}

/** How many decimals a decimal string has, at most `max` (a quantity is shown as it came). */
export function decimalsOf(value: string, max = 8): number {
  const dot = value.indexOf(".");
  if (dot < 0) return 0;
  const digits = value.slice(dot + 1).replace(/0+$/, "").length;
  return Math.min(digits, max);
}
