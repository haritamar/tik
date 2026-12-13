import type { TFunction } from "i18next";

import type { ReturnsOut } from "../../analytics/queries";
import { type PeriodOut, rateOf, yearOf } from "../../analytics/rates";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";

export type Measure = "mwr" | "twr";

/** A row's XIRR (mwr) or TWR, nominal or real. */
export function measure(row: PeriodOut | undefined, kind: Measure, real: boolean): number | null {
  if (!row) return null;
  if (kind === "mwr") return rateOf(real ? row.real_mwr : row.mwr);
  return rateOf(real ? row.real_twr : row.twr);
}

/**
 * The whole scope's rows: the total's when there is one, else the only account's when the scope
 * is a single account. Several accounts without a total (it couldn't be computed) give nothing:
 * one account's figures are never passed off as the portfolio's.
 */
export function scopeRows(rows: readonly PeriodOut[]): PeriodOut[] {
  const totals = rows.filter((r) => r.account_id === null);
  if (totals.length > 0) return totals;
  const accounts = new Set(rows.map((r) => r.account_id));
  return accounts.size <= 1 ? [...rows] : [];
}

/** Every year any row covers, oldest first. */
export function yearsIn(rows: readonly PeriodOut[]): number[] {
  return [...new Set(rows.map(yearOf))].sort((a, b) => a - b);
}

/** A range of calendar years, both ends in it. */
export interface YearSpan {
  from: number;
  to: number;
}

/** The years two URL values name; null unless both are years, in order, and cover one of `years`. */
export function spanFromParams(
  from: string | null,
  to: string | null,
  years: readonly number[],
): YearSpan | null {
  if (!/^\d{4}$/.test(from ?? "") || !/^\d{4}$/.test(to ?? "")) return null;
  const span = { from: Number(from), to: Number(to) };
  return years.some((y) => y >= span.from && y <= span.to) ? span : null;
}

/** The last `count` calendar years up to the latest of `years` (a year to date counts as one);
 * null for all of them. */
export function lastYears(years: readonly number[], count: number | null): YearSpan | null {
  if (count === null || years.length === 0) return null;
  const to = Math.max(...years);
  return { from: to - count + 1, to };
}

export interface AccountReturns {
  accountId: number;
  whole: PeriodOut | undefined;
  byYear: Map<number, PeriodOut>;
  /** Valued only to this day (its latest report), before the request's end: marked †. */
  valuedTo: string | null;
  /** Estimated from its investment track after its latest report (then `valuedTo` is its end). */
  estimate: PeriodOut["estimate"];
}

/** One entry per account, in the order the API lists them. */
export function accountTable(returns: ReturnsOut): AccountReturns[] {
  const ids: number[] = [];
  for (const r of [...returns.all_time, ...returns.rows]) {
    if (r.account_id !== null && !ids.includes(r.account_id)) ids.push(r.account_id);
  }
  return ids.map((id) => {
    const whole = returns.all_time.find((r) => r.account_id === id);
    return {
      accountId: id,
      whole,
      byYear: new Map(returns.rows.filter((r) => r.account_id === id).map((r) => [yearOf(r), r])),
      valuedTo: whole?.valued_to ?? null,
      estimate: whole?.estimate ?? null,
    };
  });
}

/** Rows by year, keyed by year (for a security's or an account's cells). */
export function byYear(rows: readonly PeriodOut[]): Map<number, PeriodOut> {
  return new Map(rows.map((r) => [yearOf(r), r]));
}

/** A cell tinted by the sign and size of its rate; the text keeps the sign, so colour is never alone. */
export function cellColors(rate: number | null): { background: string; color: string } {
  if (rate === null) return { background: token("soft"), color: token("none") };
  const strength = Math.round(8 + 22 * Math.min(1, Math.abs(rate) / 0.2));
  const tint = rate >= 0 ? "pos-cell" : "neg-cell";
  return {
    background: `color-mix(in srgb, ${token(tint)} ${String(strength)}%, transparent)`,
    color: token(rate >= 0 ? "pos-cell-text" : "neg-cell-text"),
  };
}

/** "2024", "2026 to date", "2023 from 10/06", "2025 to 15/06". */
export function yearLabel(row: PeriodOut, end: string, t: TFunction): string {
  const year = yearOf(row);
  if (!row.partial) return String(year);
  if (!row.start.endsWith("-01-01"))
    return t("returns.fromDate", { year, date: formatDate(row.start, { short: true }) });
  if (row.end === end) return t("analytics.yearToDate", { year });
  return t("returns.toDate", { year, date: formatDate(row.end, { short: true }) });
}
