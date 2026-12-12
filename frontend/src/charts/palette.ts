import { token, type TokenName } from "../theme/theme";

const SERIES: readonly TokenName[] = [
  "series-1",
  "series-2",
  "series-3",
  "series-4",
  "series-5",
  "series-6",
  "series-7",
  "series-8",
];

/** A colour per slice in order; slices past the palette share its last colour. */
export function seriesColor(index: number): string {
  return token(SERIES[Math.min(index, SERIES.length - 1)] ?? "series-8");
}
