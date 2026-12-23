import { describe, expect, it } from "vitest";

import { subtractDecimals, sumDecimals } from "./decimal";

describe("exact decimals", () => {
  it("adds with no float error", () => {
    expect(sumDecimals(["0.1", "0.2", "100"])).toBe("100.3");
    expect(sumDecimals([])).toBe("0");
    expect(sumDecimals(["x", "5"])).toBe("5");
  });

  it("subtracts, below zero too", () => {
    expect(subtractDecimals("1000000.50", "400000.25")).toBe("600000.25");
    expect(subtractDecimals("1", "2.5")).toBe("-1.5");
    expect(subtractDecimals("5", "5")).toBe("0");
    expect(subtractDecimals("5", "x")).toBeNull();
  });
});
