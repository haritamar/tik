import { describe, expect, it } from "vitest";

import {
  formatDate,
  formatMoney,
  formatMonth,
  formatNumber,
  formatPercent,
  formatPrice,
  formatUnits,
  isFiat,
} from "./format";

describe("formatMoney", () => {
  it("formats whole shekels in both languages, without bidi marks", () => {
    expect(formatMoney("2458400", "ILS", "he")).toBe("2,458,400\u00a0₪");
    expect(formatMoney("2458400", "ILS", "en")).toBe("₪2,458,400");
    expect(formatMoney("2458400.4", "ILS", "he")).not.toMatch(/[‎‏]/);
  });

  it("keeps a decimal string exact (no float rounding)", () => {
    expect(formatMoney("0.10000000000000001", "USD", "en", { amount: "single" })).toBe("$0.10");
    expect(formatMoney("12345678901234567.89", "ILS", "en", { amount: "single" })).toBe(
      "₪12,345,678,901,234,567.89",
    );
  });

  it("shows cents for a single transaction and whole units for totals", () => {
    expect(formatMoney("-5536.4", "ILS", "en", { amount: "single" })).toBe("-₪5,536.40");
    expect(formatMoney("-3.12", "USD", "en", { amount: "single" })).toBe("-$3.12");
    expect(formatMoney("-3.12", "USD", "en")).toBe("-$3");
  });

  it("shows crypto with up to 8 decimals and its code, never failing on a non-ISO code", () => {
    expect(isFiat("ILS")).toBe(true);
    expect(isFiat("USDT")).toBe(false);
    expect(isFiat("ils")).toBe(true);
    expect(formatMoney("5", "usd", "en", { amount: "single" })).toBe("$5.00");
    expect(formatMoney("0.5", "btc", "en")).toBe("0.5 BTC");
    expect(formatMoney("0.000123456789", "BTC", "en")).toBe("0.00012346 BTC");
    expect(formatMoney("1.5", "ETH", "en", { amount: "single" })).toBe("1.5 ETH");
    expect(formatMoney("-12.25", "USDT", "he")).toBe("-12.25 USDT");
    expect(formatMoney("3", "BTC", "en", { signed: true })).toBe("+3 BTC");
    expect(formatMoney("1234567", "XYZW", "en", { compact: true })).toBe("1.23M XYZW");
  });

  it("signs a change, and never prints a signed zero", () => {
    expect(formatMoney("152000", "ILS", "en", { signed: true })).toBe("+₪152,000");
    expect(formatMoney("-42700", "ILS", "en", { signed: true })).toBe("-₪42,700");
    expect(formatMoney("0", "ILS", "en", { signed: true })).toBe("₪0");
    expect(formatMoney("-0", "ILS", "en")).toBe("₪0");
    expect(formatMoney("-0.001", "ILS", "en")).toBe("₪0");
  });

  it("has a compact form for axes and small labels", () => {
    expect(formatMoney("1865712", "ILS", "en", { compact: true })).toBe("₪1.87M");
    expect(formatMoney("592688", "ILS", "en", { compact: true })).toBe("₪593K");
  });
});

describe("formatPercent", () => {
  it("formats a rate given as a fraction", () => {
    expect(formatPercent(0.072, "en")).toBe("7.2%");
    expect(formatPercent(0.072, "he")).toBe("7.2%");
    expect(formatPercent(-0.143, "en")).toBe("-14.3%");
  });

  it("signs when asked, with no signed zero", () => {
    expect(formatPercent(0.118, "en", { signed: true })).toBe("+11.8%");
    expect(formatPercent(0, "en", { signed: true })).toBe("0.0%");
    expect(formatPercent(-0.00001, "en")).toBe("0.0%");
  });

  it("takes the number of decimals", () => {
    expect(formatPercent(0.25, "en", { decimals: 0 })).toBe("25%");
  });
});

describe("formatNumber", () => {
  it("formats quantities", () => {
    expect(formatNumber("500", "he")).toBe("500");
    expect(formatNumber("1234.5678", "en", 2)).toBe("1,234.57");
    expect(formatNumber("0.00012345", "en", 8)).toBe("0.00012345");
  });
});

describe("formatDate", () => {
  it("gives DD/MM/YYYY, or DD/MM when short", () => {
    expect(formatDate("2026-11-13")).toBe("13/11/2026");
    expect(formatDate("2026-01-05", { short: true })).toBe("05/01");
  });

  it("refuses anything but an ISO date", () => {
    expect(() => formatDate("13/11/2026")).toThrow("not an ISO date");
  });
});

describe("formatMonth", () => {
  it("gives MM/YYYY", () => {
    expect(formatMonth("2026-09-30")).toBe("09/2026");
  });

  it("refuses anything but an ISO date", () => {
    expect(() => formatMonth("09/2026")).toThrow("not an ISO date");
  });
});

describe("units and prices", () => {
  it("keeps up to 8 decimals for units and trims trailing zeros", () => {
    expect(formatUnits("12", "en")).toBe("12");
    expect(formatUnits("0.12345678", "en")).toBe("0.12345678");
    expect(formatUnits("1234.5000", "en")).toBe("1,234.5");
  });
  it("shows a price with at least two decimals in its currency", () => {
    expect(formatPrice("14", "ILS", "en")).toBe("₪14.00");
    expect(formatPrice("30000.5", "USD", "en")).toBe("$30,000.50");
    expect(formatPrice("0.00012345", "BTC", "en")).toBe("0.00012345 BTC");
  });
});
