import type { TFunction } from "i18next";

import { formatDate } from "../../lib/format";

/** A calendar year by its number, or the part of it with the day it starts or ends on. */
export function periodName(p: { start: string; end: string }, t: TFunction): string {
  const year = p.start.slice(0, 4);
  if (!p.start.endsWith("-01-01"))
    return t("returns.fromDate", { year, date: formatDate(p.start, { short: true }) });
  if (!p.end.endsWith("-12-31"))
    return t("returns.toDate", { year, date: formatDate(p.end, { short: true }) });
  return year;
}
