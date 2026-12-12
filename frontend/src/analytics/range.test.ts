import { describe, expect, it } from "vitest";

import { isSunday } from "./dates";
import { checkWindow, daysBetween, freqForDays, isIsoDay, windowFromParams } from "./range";

describe("a chart's range", () => {
  it("picks the resolution from the length: day, week, then month", () => {
    expect(freqForDays(1)).toBe("day");
    expect(freqForDays(366)).toBe("day");
    expect(freqForDays(367)).toBe("week");
    expect(freqForDays(5 * 366)).toBe("week");
    expect(freqForDays(5 * 366 + 1)).toBe("month");
  });

  it("counts days and reads ISO days strictly", () => {
    expect(daysBetween("2026-01-01", "2026-03-01")).toBe(59);
    expect(daysBetween("2024-02-28", "2024-03-01")).toBe(2);
    expect(isIsoDay("2026-02-28")).toBe(true);
    expect(isIsoDay("2026-02-30")).toBe(false);
    expect(isIsoDay("26-02-28")).toBe(false);
    expect(isIsoDay(null)).toBe(false);
    expect(isIsoDay("")).toBe(false);
    expect(isSunday("2025-03-02")).toBe(true);
    expect(isSunday("2025-03-01")).toBe(false);
  });

  it("checks a custom range against the data's span", () => {
    const check = (from: string, to: string) => checkWindow(from, to, "2024-01-01", "2026-11-15");
    expect(check("2025-01-01", "2026-01-01")).toBe("ok");
    expect(check("2024-01-01", "2026-11-15")).toBe("ok");
    expect(check("", "2026-01-01")).toBe("invalid");
    expect(check("2025-01-01", "nope")).toBe("invalid");
    expect(check("2026-01-01", "2026-01-01")).toBe("order");
    expect(check("2026-02-01", "2026-01-01")).toBe("order");
    expect(check("2023-12-31", "2026-01-01")).toBe("outside");
    expect(check("2025-01-01", "2026-11-16")).toBe("outside");
    // Before the data's span is known, only the end is bounded.
    expect(checkWindow("2000-01-01", "2001-01-01", null, "2026-11-15")).toBe("ok");
  });

  it("reads a range from the URL only when it can be shown", () => {
    const read = (from: string | null, to: string | null) =>
      windowFromParams(from, to, "2024-01-01", "2026-11-15");
    expect(read("2025-01-01", "2025-06-01")).toEqual({ from: "2025-01-01", to: "2025-06-01" });
    expect(read(null, "2025-06-01")).toBeNull();
    expect(read("2025-01-01", null)).toBeNull();
    expect(read("2025-06-01", "2025-01-01")).toBeNull();
    expect(read("2020-01-01", "2025-01-01")).toBeNull();
    expect(read("x", "y")).toBeNull();
  });
});
