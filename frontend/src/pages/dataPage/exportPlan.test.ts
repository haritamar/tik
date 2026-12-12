import { describe, expect, it } from "vitest";

import { addDays, exportPlan, localToday, splitRange } from "./exportPlan";

describe("exportPlan", () => {
  it("asks Excellence for one file per calendar quarter, from the day after coverage", () => {
    expect(exportPlan("excellence", "2026-09-30", "2027-01-20")).toEqual({
      fetched: false,
      holdings: true,
      yearly: false,
      quietHint: true,
      files: [
        { from: "2026-10-01", to: "2026-12-31" },
        { from: "2027-01-01", to: "2027-01-20" },
      ],
    });
  });

  it("asks Spark for one file per calendar year", () => {
    expect(exportPlan("spark", "2025-06-15", "2026-11-15").files).toEqual([
      { from: "2025-06-16", to: "2025-12-31" },
      { from: "2026-01-01", to: "2026-11-15" },
    ]);
  });

  it("asks Otsar for one file, and Phoenix without a holdings report", () => {
    expect(exportPlan("otsar", "2026-10-31", "2026-11-15").files).toEqual([
      { from: "2026-11-01", to: "2026-11-15" },
    ]);
    expect(exportPlan("phoenix", "2026-09-30", "2026-11-15").holdings).toBe(false);
    expect(exportPlan("clal", "2026-09-30", "2026-11-15").holdings).toBe(false);
  });

  it("asks for whole years' reports when only the yearly one is read", () => {
    const years = (asOf: string | null, today: string) =>
      exportPlan("clal", asOf, today, "yearly").files;
    expect(exportPlan("clal", "2024-12-31", "2027-02-01", "yearly")).toEqual({
      fetched: false,
      holdings: false,
      yearly: true,
      quietHint: false,
      files: [
        { from: "2025-01-01", to: "2025-12-31" },
        { from: "2026-01-01", to: "2026-12-31" },
      ],
    });
    // Up to date: the year that hasn't ended yet, never a part of it.
    expect(years("2025-12-31", "2026-11-15")).toEqual([{ from: "2026-01-01", to: "2026-12-31" }]);
    expect(years(null, "2026-11-15")).toEqual([]);
    // A Phoenix policy is read the same way.
    expect(exportPlan("phoenix", "2025-12-31", "2026-11-15", "yearly")).toEqual({
      fetched: false,
      holdings: false,
      yearly: true,
      quietHint: false,
      files: [{ from: "2026-01-01", to: "2026-12-31" }],
    });
    // Another account chosen as yearly still exports what its site gives.
    expect(exportPlan("otsar", "2026-10-31", "2026-11-15", "yearly").yearly).toBe(false);
    expect(exportPlan("clal", "2026-09-30", "2026-11-15", "quarterly").yearly).toBe(false);
  });

  it("asks for all history when nothing is covered yet, and nothing when up to today", () => {
    expect(exportPlan("otsar", null, "2026-11-15").files).toEqual([]);
    expect(exportPlan("otsar", "2026-11-15", "2026-11-15").files).toEqual([]);
  });

  it("hints at a quiet period only where the site won't export one, after a first file", () => {
    const hint = (institution: Parameters<typeof exportPlan>[0], asOf: string | null) =>
      exportPlan(institution, asOf, "2026-11-15").quietHint;
    expect(hint("excellence", "2026-10-31")).toBe(true);
    // No days in between to ask about: no file yet, or covered up to today.
    expect(hint("excellence", null)).toBe(false);
    expect(hint("excellence", "2026-11-15")).toBe(false);
    for (const other of ["otsar", "spark", "phoenix", "clal", "kraken", "ibkr"] as const) {
      expect(hint(other, "2026-10-31")).toBe(false);
    }
  });

  it("fetches the API sources", () => {
    expect(exportPlan("kraken", "2026-11-01", "2026-11-15")).toEqual({
      fetched: true,
      files: [],
      holdings: false,
      yearly: false,
      quietHint: false,
    });
    expect(exportPlan("ibkr", null, "2026-11-15").fetched).toBe(true);
  });

  it("does date arithmetic on ISO dates across month and leap-year ends", () => {
    expect(addDays("2024-02-28", 1)).toBe("2024-02-29");
    expect(addDays("2026-12-31", 1)).toBe("2027-01-01");
    expect(splitRange({ from: "2026-02-10", to: "2026-03-05" }, "quarter")).toEqual([
      { from: "2026-02-10", to: "2026-03-05" },
    ]);
    expect(() => addDays("15/11/2026", 1)).toThrow();
  });

  it("gives today in Israel, as the backend does, whatever the machine's zone", () => {
    expect(localToday(new Date("2026-01-05T22:30:00Z"))).toBe("2026-01-06");
    expect(localToday(new Date("2026-07-05T20:30:00Z"))).toBe("2026-07-05");
  });
});
