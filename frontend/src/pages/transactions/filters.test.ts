import { describe, expect, it } from "vitest";

import {
  activeFilters,
  badRange,
  decimalsOf,
  type Filters,
  isZero,
  NO_FILTERS,
  PAGE_SIZE,
  presetRange,
  todayIso,
  toQuery,
  withoutFilter,
} from "./filters";

const f = (over: Partial<Filters>): Filters => ({ ...NO_FILTERS, ...over });

describe("period presets", () => {
  it("cut the dates from today", () => {
    const today = "2026-11-13";
    expect(presetRange(f({ preset: "all" }), today)).toEqual({ from: "", to: "" });
    expect(presetRange(f({ preset: "thisMonth" }), today)).toEqual({
      from: "2026-11-01",
      to: today,
    });
    expect(presetRange(f({ preset: "lastMonth" }), today)).toEqual({
      from: "2026-10-01",
      to: "2026-10-31",
    });
    expect(presetRange(f({ preset: "thisYear" }), today)).toEqual({
      from: "2026-01-01",
      to: today,
    });
    expect(presetRange(f({ preset: "custom", from: "2026-02-03", to: "" }), today)).toEqual({
      from: "2026-02-03",
      to: "",
    });
  });

  it("know last month's length, across a year and in a leap year", () => {
    expect(presetRange(f({ preset: "lastMonth" }), "2026-01-20")).toEqual({
      from: "2025-12-01",
      to: "2025-12-31",
    });
    expect(presetRange(f({ preset: "lastMonth" }), "2028-03-01")).toEqual({
      from: "2028-02-01",
      to: "2028-02-29",
    });
  });

  it("refuse a range that ends before it starts", () => {
    expect(badRange(f({ preset: "custom", from: "2026-05-02", to: "2026-05-01" }))).toBe(true);
    expect(badRange(f({ preset: "custom", from: "2026-05-01", to: "2026-05-01" }))).toBe(false);
    expect(badRange(f({ preset: "custom", from: "2026-05-02" }))).toBe(false);
    expect(badRange(f({ preset: "thisYear", from: "2026-05-02", to: "2026-05-01" }))).toBe(false);
  });

  it("take today in the browser's time zone", () => {
    expect(todayIso(new Date(2026, 0, 5, 23, 30))).toBe("2026-01-05");
  });
});

describe("the request", () => {
  it("is only the order and the page with no filters", () => {
    expect(toQuery(NO_FILTERS, "2026-11-13", "desc", 1)).toEqual({
      order: "desc",
      page: 1,
      page_size: PAGE_SIZE,
    });
  });

  it("carries every filter in effect", () => {
    const query = toQuery(
      f({
        q: "  etf ",
        accountId: 3,
        type: "BUY",
        securityId: 9,
        preset: "lastMonth",
        external: true,
      }),
      "2026-11-13",
      "asc",
      2,
    );
    expect(query).toEqual({
      order: "asc",
      page: 2,
      page_size: PAGE_SIZE,
      q: "etf",
      account_id: 3,
      type: ["BUY"],
      security_id: 9,
      from: "2026-10-01",
      to: "2026-10-31",
      external: true,
    });
  });
});

describe("chips", () => {
  it("list the filters in effect and remove one at a time", () => {
    const all = f({
      q: "x",
      accountId: 1,
      type: "SELL",
      securityId: 2,
      preset: "custom",
      from: "2026-01-01",
      to: "2026-02-01",
      external: true,
    });
    const kinds = activeFilters(all);
    expect(kinds).toEqual(["q", "account", "type", "security", "from", "to", "external"]);
    let rest = all;
    for (const kind of kinds) rest = withoutFilter(rest, kind);
    expect(activeFilters(rest)).toEqual([]);
    expect(rest).toEqual({ ...NO_FILTERS, preset: "custom" });
  });

  it("show a preset as one chip, and a blank search as none", () => {
    const filters = f({ preset: "thisMonth", q: "  " });
    expect(activeFilters(filters)).toEqual(["preset"]);
    expect(withoutFilter(filters, "preset").preset).toBe("all");
  });
});

describe("decimal strings", () => {
  it("are zero or not, as text", () => {
    for (const zero of ["0", "-0", "0.00", "0.", null, undefined]) expect(isZero(zero)).toBe(true);
    for (const value of ["0.01", "-3", "10"]) expect(isZero(value)).toBe(false);
  });

  it("keep the decimals they came with, up to a cap", () => {
    expect(decimalsOf("10")).toBe(0);
    expect(decimalsOf("10.50")).toBe(1);
    expect(decimalsOf("0.00041")).toBe(5);
    expect(decimalsOf("0.123456789012")).toBe(8);
    expect(decimalsOf("3.612345678", 4)).toBe(4);
  });
});
