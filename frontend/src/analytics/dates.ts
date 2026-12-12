import type { Language } from "../i18n";
import { formatDate } from "../lib/format";

const LOCALE: Record<Language, string> = { he: "he-IL", en: "en-US" };

function parts(iso: string): [number, number, number] {
  const [y, m, d] = iso.split("-").map(Number);
  return [y ?? 0, m ?? 1, d ?? 1];
}

/** Whether an ISO day is the last of its month. */
export function isMonthEnd(iso: string): boolean {
  const [y, m, d] = parts(iso);
  return new Date(Date.UTC(y, m, 0)).getUTCDate() === d;
}

/** "November 2026" for a month end, the full date otherwise (the series' last point, today). */
export function pointTitle(iso: string, language: Language): string {
  if (!isMonthEnd(iso)) return formatDate(iso);
  const [y, m] = parts(iso);
  return new Intl.DateTimeFormat(LOCALE[language], {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  }).format(new Date(Date.UTC(y, m - 1, 1)));
}

/** "11/2026", under a time axis. */
export function monthTick(iso: string): string {
  const [y, m] = parts(iso);
  return `${String(m).padStart(2, "0")}/${String(y)}`;
}

/** The ISO day `years` years before `iso` (29 February becomes 28 February). */
export function yearsBefore(iso: string, years: number): string {
  const [y, m, d] = parts(iso);
  const back = new Date(Date.UTC(y - years, m - 1, 1));
  const last = new Date(Date.UTC(y - years, m, 0)).getUTCDate();
  back.setUTCDate(Math.min(d, last));
  return back.toISOString().slice(0, 10);
}

/** Today in the browser's own calendar, as an ISO day. */
export function todayIso(now: Date = new Date()): string {
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${String(y)}-${m}-${d}`;
}

/** Whether an ISO day is a Sunday (the end of the series' weeks). */
export function isSunday(iso: string): boolean {
  const [y, m, d] = parts(iso);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay() === 0;
}
