import type { components } from "../api/schema";
import type { Language } from "../i18n";
import { formatPercent } from "../lib/format";
import { token } from "../theme/theme";

export type ReturnOut = components["schemas"]["ReturnOut"];
export type PeriodOut = components["schemas"]["PeriodOut"];

/** A return's rate, or null when there is none (no solution, no data). */
export function rateOf(r: ReturnOut | null | undefined): number | null {
  return r?.rate ?? null;
}

/** "+7.2%", "−3.1%", or "—" when there is no rate. */
export function formatRate(
  rate: number | null | undefined,
  language: Language,
  signed = true,
): string {
  if (rate === null || rate === undefined) return "—";
  return formatPercent(rate, language, { signed });
}

/** Gain green, loss red, nothing muted; the sign is always shown too, so colour is never alone. */
export function rateColor(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return token("none");
  if (rate > 0) return token("gain");
  if (rate < 0) return token("loss");
  return token("text");
}

/** The year a by-year row covers. */
export function yearOf(row: PeriodOut): number {
  return Number(row.start.slice(0, 4));
}

/** The best full calendar year's XIRR (partial years never count), or null. */
export function bestYear(
  rows: readonly PeriodOut[],
  real: boolean,
): { year: number; rate: number } | null {
  let best: { year: number; rate: number } | null = null;
  for (const row of rows) {
    if (row.partial) continue;
    const rate = rateOf(real ? row.real_mwr : row.mwr);
    if (rate === null) continue;
    if (best === null || rate > best.rate) best = { year: yearOf(row), rate };
  }
  return best;
}
