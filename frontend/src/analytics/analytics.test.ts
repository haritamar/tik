import { describe, expect, it } from "vitest";

import { createI18n } from "../i18n";
import {
  buildBreakdown,
  dataAsOf,
  heldAccounts,
  marginLoans,
  visibleRows,
} from "../pages/home/rows";
import { withTrades } from "../pages/returns/SecurityDrawer";
import { cellColors, measure, scopeRows, yearLabel } from "../pages/returns/shape";
import { ACCOUNTS, ALLOCATION, HEALTH, period, ret, RETURNS, SUMMARY } from "../testing/fakeApi";
import { isMonthEnd, monthTick, pointTitle, todayIso, yearsBefore } from "./dates";
import { bestYear, formatRate, rateColor, rateOf } from "./rates";

describe("dates", () => {
  it("names month ends by their month and other days in full", () => {
    expect(isMonthEnd("2024-02-29")).toBe(true);
    expect(isMonthEnd("2026-11-15")).toBe(false);
    expect(pointTitle("2026-10-31", "en")).toBe("October 2026");
    expect(pointTitle("2026-11-15", "he")).toBe("15/11/2026");
    expect(monthTick("2026-03-31")).toBe("03/2026");
  });

  it("counts years back, and today in the browser's calendar", () => {
    expect(yearsBefore("2026-11-15", 3)).toBe("2023-11-15");
    expect(yearsBefore("2024-02-29", 1)).toBe("2023-02-28");
    expect(todayIso(new Date(2026, 0, 5))).toBe("2026-01-05");
  });
});

describe("rates", () => {
  it("formats, colours and picks the best full year", () => {
    expect(rateOf(null)).toBeNull();
    expect(formatRate(0.072, "en")).toBe("+7.2%");
    expect(formatRate(null, "en")).toBe("—");
    expect(formatRate(0.05, "en", false)).toBe("5.0%");
    expect(rateColor(0.1)).toContain("gain");
    expect(rateColor(-0.1)).toContain("loss");
    expect(rateColor(0)).toContain("text");
    expect(rateColor(null)).toContain("none");
    const rows = scopeRows(RETURNS.rows);
    expect(bestYear(rows, false)).toEqual({ year: 2025, rate: 0.12 });
    expect(
      bestYear([period({ start: "2026-01-01", end: "2026-11-15", partial: true })], false),
    ).toBeNull();
    expect(
      bestYear([period({ start: "2025-01-01", end: "2025-12-31", real_mwr: null })], true),
    ).toBeNull();
  });
});

describe("returns shaping", () => {
  const t = createI18n("en").t;

  it("labels partial years by what they cover", () => {
    const end = "2026-11-15";
    expect(yearLabel(period({ start: "2025-01-01", end: "2025-12-31" }), end, t)).toBe("2025");
    expect(yearLabel(period({ start: "2026-01-01", end, partial: true }), end, t)).toBe(
      "2026 to date",
    );
    expect(
      yearLabel(period({ start: "2023-06-10", end: "2023-12-31", partial: true }), end, t),
    ).toBe("2023 from 10/06");
    expect(
      yearLabel(period({ start: "2025-01-01", end: "2025-06-15", partial: true }), end, t),
    ).toBe("2025 to 15/06");
  });

  it("reads nominal or real, and tints cells by sign", () => {
    const row = period({ start: "2025-01-01", end: "2025-12-31" });
    expect(measure(row, "twr", true)).toBe(0.01);
    expect(measure(undefined, "mwr", false)).toBeNull();
    expect(scopeRows([row])).toEqual([row]);
    expect(cellColors(0.1).color).toContain("pos-cell-text");
    expect(cellColors(-0.3).background).toContain("30%");
    expect(cellColors(null).color).toContain("none");
  });

  it("places trades on the first point at or after them", () => {
    const point = (key: string) => ({ key, title: key, tick: key, values: {}, display: {} });
    const labels = {
      buys: (n: number) => `${String(n)}b`,
      sells: (n: number) => `${String(n)}s`,
      bought: "B",
      sold: "S",
    };
    const out = withTrades(
      [point("a"), point("b")],
      ["2026-01-31", "2026-02-28"],
      [
        { value_date: "2026-01-10", type: "BUY" },
        { value_date: "2026-01-20", type: "BUY" },
        { value_date: "2026-02-03", type: "SELL" },
        { value_date: "2026-03-03", type: "SELL" },
      ],
      labels,
    );
    expect(out[0]?.marks?.map((m) => m.direction)).toEqual(["up"]);
    expect(out[0]?.extra?.map((r) => r.value)).toEqual(["2b"]);
    expect(out[1]?.extra?.[0]).toMatchObject({ value: "1s", separated: true });
  });
});

describe("the Home breakdown", () => {
  it("nests groups, accounts and holdings, then the total", () => {
    const rows = buildBreakdown({
      summary: SUMMARY,
      accounts: ACCOUNTS,
      health: HEALTH,
      allocation: ALLOCATION,
    });
    expect(rows.map((r) => r.kind)).toEqual(["group", "group", "total"]);
    expect(rows[1]?.held).toBe(true);
    const broker = rows[0]?.children[0];
    expect(broker).toMatchObject({
      name: "Broker A",
      asOf: "2026-11-10",
      share: 0.6,
      accountKind: "brokerage",
    });
    expect(broker?.children.map((h) => h.securityId)).toEqual([10, null]);
    expect(rows[1]?.children[0]?.asOf).toBe("2026-09-30");
    expect(visibleRows(rows, new Set())).toHaveLength(3);
    expect(visibleRows(rows, new Set(["group-investments", "account-1"]))).toHaveLength(6);
  });

  it("finds held accounts, margin loans and the data's last day", () => {
    expect(heldAccounts(SUMMARY).map((l) => l.account_id)).toEqual([2]);
    expect(marginLoans(ALLOCATION).map((h) => h.value)).toEqual(["-5000"]);
    expect(marginLoans(undefined)).toEqual([]);
    expect(dataAsOf(undefined)).toBeNull();
    const flat = buildBreakdown({
      summary: {
        ...SUMMARY,
        group_totals: [],
        total: null,
        lines: [{ ...(SUMMARY.lines[0] as (typeof SUMMARY.lines)[number]), nominal: ret(0.1) }],
      },
      accounts: [],
      health: [],
    });
    expect(flat.map((r) => [r.kind, r.name])).toEqual([["account", "x"]]);
  });
});
