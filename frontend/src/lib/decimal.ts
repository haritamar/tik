// Exact decimal arithmetic for the two places that must subtract amounts the API sent as strings
// (the part of the price still to pay in the form, and the mortgage's part of what is owed).
// Everything else shows what the API computed.

const PLACES = 12;
const SCALE = 10n ** BigInt(PLACES);

/** A decimal string as whole units of 10^-12, or null when it isn't one. */
function units(text: string): bigint | null {
  const m = /^(-?)(\d+)(?:\.(\d{1,12}))?$/.exec(text.trim());
  if (!m) return null;
  const whole = BigInt(m[2] ?? "0") * SCALE + BigInt((m[3] ?? "").padEnd(PLACES, "0") || "0");
  return m[1] === "-" ? -whole : whole;
}

function text(value: bigint): string {
  const negative = value < 0n;
  const abs = negative ? -value : value;
  const whole = (abs / SCALE).toString();
  const fraction = (abs % SCALE).toString().padStart(PLACES, "0").replace(/0+$/, "");
  return `${negative ? "-" : ""}${whole}${fraction ? `.${fraction}` : ""}`;
}

/** The sum of decimal strings, exactly; unreadable ones count as 0. */
export function sumDecimals(amounts: readonly string[]): string {
  return text(amounts.reduce((total, a) => total + (units(a) ?? 0n), 0n));
}

/** `a - b`, exactly; null when either isn't a decimal. */
export function subtractDecimals(a: string, b: string): string | null {
  const x = units(a);
  const y = units(b);
  return x === null || y === null ? null : text(x - y);
}
