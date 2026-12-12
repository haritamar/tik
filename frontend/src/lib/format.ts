import type { Language } from "../i18n";

// Formatting only: money arrives from the API as decimal strings and is passed to
// Intl as a string, so no arithmetic (and no float rounding) happens here.

const NUMBER_LOCALE: Record<Language, string> = { he: "he-IL", en: "en-US" };

// Intl puts bidi marks around Hebrew-locale numbers; the UI isolates values with
// <bdi> instead, so the marks are removed for clean, comparable strings.
const BIDI_MARKS = /[‎‏؜]/g;

function clean(text: string): string {
  return text.replace(BIDI_MARKS, "");
}

/** A decimal string as the API sends money and quantities; formatted as is, never as a float. */
export type Decimal = string;

// Currencies Intl knows (ISO 4217). Anything else (BTC, USDT…) is crypto: up to 8 decimals,
// shown as the number followed by its code.
const ISO_CURRENCIES = new Set(Intl.supportedValuesOf("currency"));

export function isFiat(currency: string): boolean {
  return ISO_CURRENCIES.has(currency.toUpperCase());
}

export interface MoneyOptions {
  /** A total (whole units) or a single transaction's amount (cents). Crypto: up to 8 either way. */
  amount?: "total" | "single";
  /** Short form for axes and small labels: ₪1.9M. */
  compact?: boolean;
  /** Show "+" on positive amounts (a change, a gain). */
  signed?: boolean;
}

export function formatMoney(
  value: Decimal,
  currency: string,
  language: Language,
  options: MoneyOptions = {},
): string {
  const { amount = "total", compact = false, signed = false } = options;
  const code = currency.toUpperCase();
  const signDisplay = signed ? "exceptZero" : "negative";
  if (!isFiat(code)) {
    const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
      signDisplay,
      ...(compact
        ? { notation: "compact", maximumSignificantDigits: 3 }
        : { minimumFractionDigits: 0, maximumFractionDigits: 8 }),
    });
    return `${clean(format.format(value as Intl.StringNumericLiteral))} ${code}`;
  }
  const decimals = amount === "single" ? 2 : 0;
  const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
    style: "currency",
    currency: code,
    currencyDisplay: "narrowSymbol",
    signDisplay,
    ...(compact
      ? { notation: "compact", maximumSignificantDigits: 3 }
      : { minimumFractionDigits: decimals, maximumFractionDigits: decimals }),
  });
  return clean(format.format(value as Intl.StringNumericLiteral));
}

export interface PercentOptions {
  decimals?: number;
  signed?: boolean;
}

/** A rate as a fraction (0.072) → "7.2%". */
export function formatPercent(
  rate: number,
  language: Language,
  options: PercentOptions = {},
): string {
  const { decimals = 1, signed = false } = options;
  const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
    style: "percent",
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
    signDisplay: signed ? "exceptZero" : "negative",
  });
  return clean(format.format(rate));
}

export function formatNumber(value: Decimal, language: Language, decimals = 0): string {
  const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
    signDisplay: "negative",
  });
  return clean(format.format(value as Intl.StringNumericLiteral));
}

const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

/** An ISO date from the API → DD/MM/YYYY in both languages (no time zone involved). */
export function formatDate(iso: string, options: { short?: boolean } = {}): string {
  const match = ISO_DATE.exec(iso);
  if (!match) throw new Error(`not an ISO date: ${iso}`);
  const [, year, month, day] = match;
  return options.short
    ? `${String(day)}/${String(month)}`
    : `${String(day)}/${String(month)}/${String(year)}`;
}

/** An ISO date from the API → MM/YYYY (a month, for estimated stretches). */
export function formatMonth(iso: string): string {
  const match = ISO_DATE.exec(iso);
  if (!match) throw new Error(`not an ISO date: ${iso}`);
  return `${String(match[2])}/${String(match[1])}`;
}

/** Units held: every decimal the API sends up to 8 (crypto), trailing zeros trimmed. */
export function formatUnits(value: Decimal, language: Language): string {
  const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
    minimumFractionDigits: 0,
    maximumFractionDigits: 8,
  });
  return clean(format.format(value as Intl.StringNumericLiteral));
}

/** A price per unit in its quoted currency: at least 2 decimals, up to 8, never rounded to
 * whole units as a total would be. */
export function formatPrice(value: Decimal, currency: string, language: Language): string {
  const code = currency.toUpperCase();
  const range = { minimumFractionDigits: 2, maximumFractionDigits: 8 };
  if (!isFiat(code)) {
    const format = new Intl.NumberFormat(NUMBER_LOCALE[language], range);
    return `${clean(format.format(value as Intl.StringNumericLiteral))} ${code}`;
  }
  const format = new Intl.NumberFormat(NUMBER_LOCALE[language], {
    style: "currency",
    currency: code,
    currencyDisplay: "narrowSymbol",
    ...range,
  });
  return clean(format.format(value as Intl.StringNumericLiteral));
}
