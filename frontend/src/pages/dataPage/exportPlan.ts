import type { AccountHealth, Institution } from "./dataApi";

// "What to export?": which files an account needs to be up to date, with the dates filled in
// (Staying up to date). Dates are ISO strings throughout; no time zone is involved.

export interface Range {
  from: string;
  to: string;
}

export interface ExportPlan {
  /** Fetched through the broker's API (`tik fetch`): no files to export. */
  fetched: boolean;
  /**
   * The transactions files, oldest first, each within the broker's history cap. Empty when the
   * account has no coverage yet: then "as far back as the broker allows".
   */
  files: Range[];
  /** A fresh holdings report too (Kraken's ledger needs none; IBKR's report holds both). */
  holdings: boolean;
  /** Only yearly reports, one file per whole year (a Clal or Phoenix managers' insurance policy). */
  yearly: boolean;
  /**
   * The site won't export days with no transactions: say to add the holdings report alone, and
   * tik asks about the days up to it (a quiet period). Only after a first transactions file.
   */
  quietHint: boolean;
}

/** How much history one file may hold. */
const CAP: Partial<Record<Institution, "quarter" | "year">> = {
  excellence: "quarter", // 3 months per file
  spark: "year", // one year per file
};

/** The sources whose export button is disabled for a period with no transactions. */
const NO_EMPTY_EXPORT: ReadonlySet<Institution> = new Set<Institution>(["excellence"]);

const ISO = /^(\d{4})-(\d{2})-(\d{2})$/;

function parts(iso: string): [number, number, number] {
  const m = ISO.exec(iso);
  if (!m) throw new Error(`not an ISO date: ${iso}`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

function iso(date: Date): string {
  return date.toISOString().slice(0, 10);
}

export function addDays(day: string, days: number): string {
  const [y, m, d] = parts(day);
  return iso(new Date(Date.UTC(y, m - 1, d + days)));
}

/** The last day of the cap's period (calendar quarter or year) that `day` falls in. */
function periodEnd(day: string, cap: "quarter" | "year"): string {
  const [y, m] = parts(day);
  const endMonth = cap === "year" ? 12 : Math.ceil(m / 3) * 3;
  return iso(new Date(Date.UTC(y, endMonth, 0)));
}

/** [from, to] cut at calendar quarters or years, oldest first. */
export function splitRange(range: Range, cap: "quarter" | "year" | undefined): Range[] {
  if (range.from > range.to) return [];
  if (!cap) return [range];
  const out: Range[] = [];
  let from = range.from;
  while (from <= range.to) {
    const end = periodEnd(from, cap);
    const to = end < range.to ? end : range.to;
    out.push({ from, to });
    from = addDays(to, 1);
  }
  return out;
}

/** The years that ended since the data, or the next one to end: its report is the next file. */
function wholeYears(dataAsOf: string | null, today: string): Range[] {
  if (dataAsOf === null) return [];
  const from = addDays(dataAsOf, 1);
  const next = periodEnd(from, "year");
  const [year] = parts(today);
  const ended = `${String(year - 1)}-12-31`;
  return splitRange({ from, to: ended > next ? ended : next }, "year");
}

export function exportPlan(
  institution: Institution,
  dataAsOf: string | null,
  today: string,
  cadence?: AccountHealth["cadence"],
): ExportPlan {
  if (institution === "kraken" || institution === "ibkr") {
    return { fetched: true, files: [], holdings: false, yearly: false, quietHint: false };
  }
  if ((institution === "clal" || institution === "phoenix") && cadence === "yearly") {
    const files = wholeYears(dataAsOf, today);
    return { fetched: false, files, holdings: false, yearly: true, quietHint: false };
  }
  const files =
    dataAsOf === null
      ? []
      : splitRange({ from: addDays(dataAsOf, 1), to: today }, CAP[institution]);
  // A pension fund's report states the balances itself: no separate holdings report.
  const holdings = institution !== "phoenix" && institution !== "clal";
  const quietHint = NO_EMPTY_EXPORT.has(institution) && files.length > 0;
  return { fetched: false, files, holdings, yearly: false, quietHint };
}

// The portfolio's time zone, as the backend's (tik.importers.kraken.LOCAL_TZ).
const APP_TZ = "Asia/Jerusalem";

/** Today where the portfolio is, as an ISO date (en-CA formats dates as YYYY-MM-DD). */
export function localToday(now: Date = new Date()): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: APP_TZ }).format(now);
}
