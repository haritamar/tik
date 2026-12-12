// Scales for the charts. Values arrive as API strings; a chart turns them into numbers only to
// place marks, and every number a person reads is the API's own string, formatted.

/** A decimal string from the API as a number, for placing a mark (never for display). */
export function plotValue(value: string | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Maps [d0, d1] onto [r0, r1]. A zero-width domain maps everything to the range's middle. */
export function linear(
  [d0, d1]: readonly [number, number],
  [r0, r1]: readonly [number, number],
): (value: number) => number {
  if (d1 === d0) return () => (r0 + r1) / 2;
  const k = (r1 - r0) / (d1 - d0);
  return (value) => r0 + (value - d0) * k;
}

function niceStep(span: number, count: number): number {
  const raw = span / Math.max(1, count);
  const power = 10 ** Math.floor(Math.log10(raw));
  const fraction = raw / power;
  const nice =
    fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 2.5 ? 2.5 : fraction <= 5 ? 5 : 10;
  return nice * power;
}

/**
 * Round tick values covering [min, max] (about `count` intervals), and the domain they span.
 * Zero is always inside, so bars and areas grow from it.
 */
export function niceDomain(
  values: readonly number[],
  count = 4,
): { domain: [number, number]; ticks: number[] } {
  const min = Math.min(0, ...values);
  const max = Math.max(0, ...values);
  if (min === max) return { domain: [0, 1], ticks: [0, 1] };
  const step = niceStep(max - min, count);
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks: number[] = [];
  // Rounded to the step's precision, so 0.1 + 0.2 never shows as 0.30000000000000004.
  const digits = Math.max(0, -Math.floor(Math.log10(step)) + 2);
  for (let v = lo; v <= hi + step / 2; v += step) ticks.push(Number(v.toFixed(digits)));
  return { domain: [lo, hi], ticks };
}

/** Where a tooltip sits beside a point at `x` percent across, so it stays inside the chart. */
export function tooltipShift(xPercent: number): string {
  if (xPercent > 66) return "translateX(calc(-100% - 12px))";
  if (xPercent < 34) return "translateX(12px)";
  return "translateX(-50%)";
}
