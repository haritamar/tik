import { describe, expect, it } from "vitest";

import { type AxisYear, type BarAxis, barAxis, everyNth, groupAt, groupPitch } from "./barAxis";

// Half the font size a character: "2019" is 28px, "'19" 21px, "Inflation" (the note) 54px.
const textWidth = (text: string, size: number) => text.length * size * 0.5;

/** Years ending in 2026, partial at both ends, each with its inflation. */
function years(n: number): AxisYear[] {
  return Array.from({ length: n }, (_, i) => {
    const year = 2027 - n + i;
    const label =
      i === 0
        ? `${String(year)} from 01/06`
        : i === n - 1
          ? `${String(year)} to 15/11`
          : String(year);
    return { year, label, note: "Inflation 3%" };
  });
}

/** The room between the centres of the closest two labels, and the widest label. */
function spacing(width: number, n: number) {
  const axis = barAxis(width, years(n), textWidth);
  const pitch = axis.scroll ? axis.scroll.slot + axis.gap : (width + axis.gap) / n;
  const shown = axis.labels.flatMap((label, i) => (label === null ? [] : [{ label, i }]));
  const steps = shown.slice(1).map((x, k) => x.i - (shown[k]?.i ?? 0));
  return {
    closest: Math.min(...steps) * pitch,
    widest: Math.max(...shown.map((x) => textWidth(x.label, 14))),
  };
}

describe("everyNth", () => {
  it("counts back from the last and always keeps the first", () => {
    expect(everyNth(5, 1)).toEqual([0, 1, 2, 3, 4]);
    expect(everyNth(17, 4)).toEqual([0, 4, 8, 12, 16]);
    // The 2nd is too close to the first, so it goes.
    expect(everyNth(18, 2)).toEqual([0, 3, 5, 7, 9, 11, 13, 15, 17]);
    expect(everyNth(2, 1)).toEqual([0, 1]);
    expect(everyNth(1, 1)).toEqual([0]);
    expect(everyNth(0, 1)).toEqual([]);
  });
});

describe("barAxis", () => {
  it("keeps whole labels and notes while each has room", () => {
    const axis = barAxis(318, years(4), textWidth);
    expect(axis).toEqual({
      dense: false,
      labels: ["2023 from 01/06", "2024", "2025", "2026 to 15/11"],
      notes: true,
      gap: 12,
      scroll: null,
    });
  });

  it("changes nothing before the chart is laid out, or for one year", () => {
    expect(barAxis(0, years(40), textWidth)).toMatchObject({ dense: false, notes: true });
    expect(barAxis(10, years(1), textWidth)).toMatchObject({ dense: false, notes: true });
    expect(barAxis(300, [], textWidth).labels).toEqual([]);
  });

  it("drops the notes first", () => {
    const axis = barAxis(318, years(6), textWidth);
    expect(axis).toMatchObject({ dense: false, notes: false });
    expect(axis.labels[0]).toBe("2021 from 01/06");
  });

  it("then shows bare years, every one while they fit", () => {
    const axis = barAxis(318, years(9), textWidth);
    expect(axis).toMatchObject({ dense: true, notes: false, scroll: null });
    expect(axis.labels[0]).toBe("2018");
    expect(axis.labels).not.toContain(null);
  });

  it("shortens the years when that shows more of them", () => {
    const axis = barAxis(318, years(12), textWidth);
    expect(axis.labels).not.toContain(null);
    expect(axis.labels[0]).toBe("'15");
  });

  it("leaves labels out, never the first or the last, and doesn't scroll at 17 years", () => {
    const axis = barAxis(318, years(17), textWidth);
    expect(axis.scroll).toBeNull();
    expect(axis.labels).toContain(null);
    expect(axis.labels[0]).toBe("2010");
    expect(axis.labels.at(-1)).toBe("2026");
  });

  it("scrolls only once the bars would be under 10px", () => {
    expect(barAxis(318, years(18), textWidth).scroll).toBeNull();
    expect(barAxis(318, years(19), textWidth).scroll).toEqual({ slot: 15, edge: 12 });
  });

  it("splits a label after a maqaf, where the browser wraps it too", () => {
    const hebrew = [
      { year: 2025, label: "2025 מ־01/06" },
      { year: 2026, label: "2026" },
    ];
    // "01/06" is 35px, the whole "מ־01/06" 49px; each group has room for 40px.
    expect(barAxis(76, hebrew, textWidth).dense).toBe(false);
    expect(barAxis(60, hebrew, textWidth).dense).toBe(true);
  });

  it("never lets two labels touch, however many years and whatever the width", () => {
    for (const width of [240, 318, 360, 700, 1100])
      for (let n = 2; n <= 60; n += 1) {
        const axis = barAxis(width, years(n), textWidth);
        expect(axis.labels[0]).not.toBeNull();
        expect(axis.labels.at(-1)).not.toBeNull();
        if (!axis.dense) continue;
        const { closest, widest } = spacing(width, n);
        expect(closest, `${String(n)} years in ${String(width)}px`).toBeGreaterThanOrEqual(
          widest + 4,
        );
      }
  });
});

describe("groupAt", () => {
  const axis: BarAxis = { dense: true, labels: [], notes: false, gap: 10, scroll: null };

  it("finds the group under a position, with half of each gap", () => {
    // Four groups of 40px, 50px apart, in 190px.
    expect(groupPitch(190, 4, axis)).toBe(50);
    expect([0, 44, 46, 94, 96, 189].map((x) => groupAt(x, 190, 4, axis))).toEqual([
      0, 0, 1, 1, 2, 3,
    ]);
    expect(groupAt(-20, 190, 4, axis)).toBe(0);
    expect(groupAt(400, 190, 4, axis)).toBe(3);
  });

  it("counts a scrolling row from its edge", () => {
    const scrolling = { ...axis, gap: 2, scroll: { slot: 15, edge: 12 } };
    expect(groupPitch(318, 40, scrolling)).toBe(17);
    expect(groupAt(0, 318, 40, scrolling)).toBe(0);
    expect(groupAt(12 + 17 * 30 + 7, 318, 40, scrolling)).toBe(30);
  });

  it("finds nothing with no groups or no width", () => {
    expect(groupAt(5, 100, 0, axis)).toBeNull();
    expect(groupAt(5, 0, 3, axis)).toBeNull();
  });
});
