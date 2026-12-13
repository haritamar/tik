// The URL's query (`/?range=3y#/returns`) is shared by every page with the hash router, so each
// page lists the params it keeps and the app drops the others when the route changes.

/** Home's wealth chart range. */
export const HOME_PARAMS = ["range", "from", "to"];

/** The growth chart's range on Returns: Home's own `range`, `from` and `to` stay Home's. */
export const GROWTH_KEYS = { range: "growth", from: "growthFrom", to: "growthTo" };

/** The period the Returns figures run from (`period=3y`, or `period=3y&periodFrom=…`). */
export const PERIOD_KEYS = { range: "period", from: "periodFrom", to: "periodTo" };

/** The years the by-year chart shows (`years=5y`, and `yearsFrom=2015&yearsTo=2019` once zoomed). */
export const YEARS_KEYS = { range: "years", from: "yearsFrom", to: "yearsTo" };

/** What Returns keeps: its scope, the security whose details are open, the charts' ranges. */
export const RETURNS_PARAMS = [
  "scope",
  "account",
  "security",
  "in",
  "past",
  PERIOD_KEYS.range,
  PERIOD_KEYS.from,
  GROWTH_KEYS.range,
  GROWTH_KEYS.from,
  GROWTH_KEYS.to,
  YEARS_KEYS.range,
  YEARS_KEYS.from,
  YEARS_KEYS.to,
];

/** What Costs keeps: whether past holdings are listed. */
export const COSTS_PARAMS = ["past"];

/** The params a route keeps (none for the other pages). */
export function paramsOf(path: string): readonly string[] {
  if (path === "/") return HOME_PARAMS;
  if (path === "/returns") return RETURNS_PARAMS;
  if (path === "/costs") return COSTS_PARAMS;
  return [];
}
