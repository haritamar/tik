import type { Account, AccountHealth } from "./dataApi";
import { distinctNotes, type NoteData } from "./Notice";

// Freshness by account (Staying up to date): how far each account's data reaches and what it
// needs next. Pure, so the order and the statuses are tested apart from the page.

/** The first day the transactions cover. */
export function coveredSince(health: AccountHealth): string | null {
  const starts = health.segments.map((s) => s.start);
  if (starts.length === 0) return health.start;
  return starts.reduce((a, b) => (b < a ? b : a));
}

export type Freshness =
  /** A held file waits for an answer: the account shows its previous data. */
  | "held"
  /** Its expected report is overdue. */
  | "stale"
  /** It ended empty and the user said it is closed: nothing is expected. */
  | "closed"
  /** Nothing imported yet. */
  | "empty"
  /** The completeness checks fail: missing transactions, or no anchor. */
  | "fail"
  | "warning"
  | "ok";

export interface Cadence {
  cadence: AccountHealth["cadence"];
  /** Detected from the source (true) or set by the user. */
  isDefault: boolean;
  /** "was due by" when stale, otherwise "next due by"; null with no data. */
  dueBy: string | null;
  stale: boolean;
  /** Closed by the user's answer: no due date, no missing-file state. */
  closed: boolean;
}

export function cadenceOf(health: AccountHealth): Cadence {
  return {
    cadence: health.cadence,
    isDefault: health.cadence_is_default,
    dueBy: health.due_by,
    stale: health.stale,
    closed: health.closed,
  };
}

export interface FreshnessRow {
  account: Account;
  health: AccountHealth;
  asOf: string | null;
  since: string | null;
  status: Freshness;
  cadence: Cadence;
  fetched: boolean;
}

const RANK: Record<Freshness, number> = {
  stale: 0,
  empty: 1,
  held: 2,
  fail: 3,
  warning: 4,
  ok: 5,
  closed: 6,
};

export function freshnessRows(accounts: Account[], health: AccountHealth[]): FreshnessRow[] {
  const byId = new Map(accounts.map((a) => [a.id, a]));
  const rows = health.flatMap((h): FreshnessRow[] => {
    const account = byId.get(h.account_id);
    if (!account) return [];
    // The end of the transaction coverage, as the API works it out (Staying up to date).
    const asOf = h.data_as_of;
    const cadence = cadenceOf(h);
    let status: Freshness;
    if (h.held_imports > 0) status = "held";
    else if (h.closed) status = "closed";
    else if (cadence.stale) status = "stale";
    else if (asOf === null) status = "empty";
    else status = h.status;
    return [
      {
        account,
        health: h,
        asOf,
        since: coveredSince(h),
        status,
        cadence,
        fetched: account.institution === "kraken" || account.institution === "ibkr",
      },
    ];
  });
  // Accounts that need something come first; otherwise the API's order.
  return rows
    .map((row, i) => ({ row, i }))
    .sort((a, b) => RANK[a.row.status] - RANK[b.row.status] || a.i - b.i)
    .map(({ row }) => row);
}

type Params = Record<string, string | number>;

/** One reason an account isn't plainly up to date: a code (the wording is in the locale files). */
export interface Reason {
  code: string;
  params: Params;
  /** The full note, for a reason with no short wording of its own. */
  note?: NoteData;
}

/** Codes whose notes are about several securities at once: one reason, with how many. */
const GROUPED: ReadonlySet<string> = new Set([
  "holdings_differ",
  "currency_unknown",
  "security_checked",
]);

/**
 * Why the account's status isn't "up to date", most important first: an overdue report, then
 * what fails, then what only warns. Several notes of one kind (a mismatch in many securities)
 * are one reason with a count.
 */
export function reasonsOf(row: FreshnessRow): Reason[] {
  const reasons: Reason[] = [];
  if (row.status === "closed" && row.asOf !== null) {
    reasons.push({ code: "closed", params: { date: row.asOf } });
  }
  if (row.status === "stale" && row.cadence.dueBy !== null) {
    reasons.push({ code: "stale", params: { date: row.cadence.dueBy } });
  }
  const messages = [...row.health.messages].sort(
    (a, b) => Number(b.level === "fail") - Number(a.level === "fail"),
  );
  const counts = new Map<string, number>();
  for (const m of distinctNotes(messages)) {
    if (GROUPED.has(m.code)) {
      const at = reasons.findIndex((r) => r.code === m.code);
      counts.set(m.code, (counts.get(m.code) ?? 0) + 1);
      if (at >= 0) continue;
    }
    reasons.push({ code: m.code, params: m.params, note: m });
  }
  return reasons.map((r) =>
    counts.has(r.code) ? { ...r, params: { ...r.params, count: counts.get(r.code) ?? 1 } } : r,
  );
}

/**
 * The question card that covers this account's problem, if one does. `currencies`: the card about
 * each security whose currency this user is asked about (an administrator's question only).
 */
export function questionLinkOf(
  row: FreshnessRow,
  heldLink: string | null,
  currencies: ReadonlyMap<number, string>,
): string | null {
  if (row.status === "held" && heldLink) return heldLink;
  for (const { code, params } of row.health.messages) {
    const id = params.security_id;
    const card = typeof id === "number" ? currencies.get(id) : undefined;
    if (card && (code === "currency_unknown" || code === "security_checked")) return card;
  }
  return null;
}
