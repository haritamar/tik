import type { components } from "../api/schema";

/** How finely a chart's range is sampled. */
export type SeriesFreq = components["schemas"]["Freq"];

const ISO = /^\d{4}-\d{2}-\d{2}$/;
const MS_PER_DAY = 86_400_000;

/** Up to a year is drawn by the day, up to five years (the API's daily limit) by the week.
 * The backend's warmer stores the default chart by the same limits (`tik/api/warming.py`). */
export const DAILY_MAX_DAYS = 366;
export const WEEKLY_MAX_DAYS = 5 * 366;

function time(iso: string): number {
  return Date.parse(`${iso}T00:00:00Z`);
}

/** Whether `iso` is a real calendar day written YYYY-MM-DD. */
export function isIsoDay(iso: string | null | undefined): iso is string {
  if (!iso || !ISO.test(iso)) return false;
  const t = time(iso);
  return !Number.isNaN(t) && new Date(t).toISOString().slice(0, 10) === iso;
}

export function daysBetween(from: string, to: string): number {
  return Math.round((time(to) - time(from)) / MS_PER_DAY);
}

/** The frequency for a range of `days`: day up to a year, week up to five years, else month. */
export function freqForDays(days: number): SeriesFreq {
  if (days <= DAILY_MAX_DAYS) return "day";
  if (days <= WEEKLY_MAX_DAYS) return "week";
  return "month";
}

export interface DayWindow {
  from: string;
  to: string;
}

export type WindowCheck = "ok" | "invalid" | "order" | "outside";

/** Whether a from/to pair can be shown: real days, from before to, inside the data's span. */
export function checkWindow(
  from: string,
  to: string,
  min: string | null,
  max: string,
): WindowCheck {
  if (!isIsoDay(from) || !isIsoDay(to)) return "invalid";
  if (from >= to) return "order";
  if ((min !== null && from < min) || to > max) return "outside";
  return "ok";
}

/** A window read from the URL, or null when it is missing or can't be shown. */
export function windowFromParams(
  from: string | null,
  to: string | null,
  min: string | null,
  max: string,
): DayWindow | null {
  if (from === null || to === null) return null;
  return checkWindow(from, to, min, max) === "ok" ? { from, to } : null;
}
