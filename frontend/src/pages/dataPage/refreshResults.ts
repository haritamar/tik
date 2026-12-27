import type { components } from "../../api/schema";

export type RefreshResult = components["schemas"]["RefreshResultOut"];

/** The codes shown as figures, not as messages. */
const FIGURES = new Set(["cpi_new", "fx_new", "prices_new", "earlier_prices_new"]);

export interface NewPrices {
  count: number;
  provider: string;
}

export interface SecurityResult {
  id: number;
  name: string;
  /** Prices fetched this time, per source (more than one when earlier ones came from abroad). */
  added: NewPrices[];
  /** Other things that happened to it (a split refetched, say). */
  notes: RefreshResult[];
}

/** A warning or failure as one card: lines of the same kind, source and reason are one card. */
export interface ProblemCard {
  key: string;
  result: RefreshResult;
  /** The securities, funds or currencies one card lists, each once (id null for a currency);
   * null for any other message. */
  items: { id: number | null; name: string }[] | null;
  /** The source the card is about (a code `data.refresh.providers` words). */
  provider: string;
  /** Funder's pages of mutual funds failed: a Maya price file can stand in (not for a bond). */
  funds: boolean;
}

/** The reasons a failure can have: each has wording in both languages. */
export const REASONS = [
  "refused",
  "rate_limited",
  "timeout",
  "unavailable",
  "changed",
  "mismatch",
  "no_prices",
  "wrong_quote",
  "other",
] as const;

/** The reason a result carries, a code this build knows (anything else is "other"); null when
 * the message names none. */
export function reasonOf(r: Pick<RefreshResult, "params">): string | null {
  const reason = r.params.reason;
  if (typeof reason !== "string") return null;
  return (REASONS as readonly string[]).includes(reason) ? reason : "other";
}

const str = (v: string | number | undefined): string => (typeof v === "string" ? v : "");

/** The failures that list what they are about: the item of a result, and its source (the
 * prices' own, the others' fixed). */
function groupedItem(
  r: RefreshResult,
): { item: { id: number | null; name: string }; provider: string } | null {
  if (r.code === "prices_failed" && r.security_id !== null)
    return {
      item: { id: r.security_id, name: r.security_name ?? "" },
      provider: str(r.params.provider),
    };
  if ((r.code === "ter_failed" || r.code === "mix_failed") && r.security_id !== null)
    return { item: { id: r.security_id, name: r.security_name ?? "" }, provider: "yahoo" };
  if (r.code === "fx_failed" || r.code === "fx_boi_failed")
    return {
      item: { id: null, name: str(r.params.currency) },
      provider: r.code === "fx_failed" ? "yahoo" : "boi",
    };
  return null;
}

/** One card per kind, source and reason, each listing what it is about once. */
function cardsOf(problems: readonly RefreshResult[]): ProblemCard[] {
  const cards: ProblemCard[] = [];
  const byKey = new Map<string, ProblemCard>();
  for (const result of problems) {
    const grouped = groupedItem(result);
    if (grouped) {
      const page = str(result.params.page); // a bond's page: other advice than a fund's
      const key = `${result.code}|${grouped.provider}|${reasonOf(result) ?? "other"}${page && `|${page}`}`;
      const found = byKey.get(key);
      if (found?.items) {
        if (!found.items.some((i) => i.id === grouped.item.id && i.name === grouped.item.name))
          found.items.push(grouped.item);
      } else {
        const card = {
          key,
          result,
          items: [grouped.item],
          provider: grouped.provider,
          funds:
            result.code === "prices_failed" && grouped.provider === "funder" && page !== "bond",
        };
        byKey.set(key, card);
        cards.push(card);
      }
    } else {
      cards.push({
        key: `${result.code}|${String(cards.length)}`,
        result,
        items: null,
        provider: "",
        funds: false,
      });
    }
  }
  return cards;
}

export interface RefreshSummary {
  /** Warnings and failures, failures first. */
  problems: RefreshResult[];
  /** The same as cards: one per source and reason, listing its securities. */
  cards: ProblemCard[];
  /** Securities with something new or something to say, in the order the job listed them. */
  changed: SecurityResult[];
  /** Securities checked with nothing new. */
  unchanged: { id: number; name: string }[];
  /** General messages that aren't figures or problems. */
  general: RefreshResult[];
  /** CPI: null when it wasn't asked for; else new months and the last of them. */
  cpi: { months: number; upTo: string | null } | null;
  /** Exchange rates: null when none were asked for; else the new days across currencies. */
  fx: { days: number } | null;
}

const num = (v: string | number | undefined): number => (typeof v === "number" ? v : 0);

/** The job's structured results, grouped for the Data page. */
export function summarize(results: readonly RefreshResult[]): RefreshSummary {
  const problems = results.filter((r) => r.level !== "info");
  problems.sort((a, b) => Number(b.level === "failure") - Number(a.level === "failure"));
  const bySecurity = new Map<number, SecurityResult>();
  const names = new Map<number, string>();
  let cpi: RefreshSummary["cpi"] = null;
  let fxDays: number | null = null;
  const general: RefreshResult[] = [];
  for (const r of results) {
    if (r.security_id === null) {
      if (r.code === "cpi_new") {
        cpi = { months: num(r.params.count), upTo: str(r.params.up_to) || null };
      } else if (r.code === "fx_new") {
        fxDays = (fxDays ?? 0) + num(r.params.count);
      } else if (r.level === "info") general.push(r);
      continue;
    }
    // Fetched before the portfolio held it, so with no count: nothing to say of it.
    if (r.code === "prices_new" && r.params.count === undefined) continue;
    names.set(r.security_id, r.security_name ?? "");
    const entry = bySecurity.get(r.security_id) ?? {
      id: r.security_id,
      name: r.security_name ?? "",
      added: [],
      notes: [],
    };
    bySecurity.set(r.security_id, entry);
    if (r.code === "prices_new" || r.code === "earlier_prices_new") {
      const count = num(r.params.count);
      const provider = r.code === "prices_new" ? str(r.params.provider) : "other_listing";
      if (count > 0) entry.added.push({ count, provider });
    } else if (r.level === "info" && !FIGURES.has(r.code)) {
      entry.notes.push(r);
    }
  }
  const inProblems = new Set(problems.map((p) => p.security_id));
  const all = [...bySecurity.values()];
  const changed = all.filter((s) => s.added.length > 0 || s.notes.length > 0);
  const unchanged = all
    .filter((s) => !changed.includes(s) && !inProblems.has(s.id))
    .map(({ id, name }) => ({ id, name }));
  return {
    problems,
    cards: cardsOf(problems),
    changed,
    unchanged,
    general,
    cpi,
    fx: fxDays === null ? null : { days: fxDays },
  };
}
