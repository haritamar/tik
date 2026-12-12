import { describe, expect, it } from "vitest";

import { clip, maskText, maskUiText, normalizeText, uiVocabulary } from "./mask";

// The browser's masking must give what the server's `remask_ui_text` gives: the first group
// holds the server's own answers for the same text (invented values only).
describe("maskUiText", () => {
  it.each([
    ["Total 1,234.56 ILS", "Total 9,999.99 ‹3›"],
    ["IL0012345678", "AA9999999999"],
    ["שלום עולם", "‹9›"],
    ["Balance 1,234.56 on 31/12/2025 for Dana Levi", "‹7› 9,999.99 ‹2› DD/MM/YYYY ‹13›"],
    ["dana@example.com 12-345678", "‹4›@‹11› 99-999999"],
    ["Home", "Home"],
    ["Net worth", "Net worth"],
    ["Updated 2025-03-04T10:20:30Z at 9:05", "‹7› YYYY-MM-DDTHH:MM:SSZ ‹2› H:MM"],
    ["(1,234.56) -5% ₪300", "(9,999.99) -9% ₪999"],
    ["Or", "‹2›"],
    ["Cancel", "Cancel"],
    ["12345678 20250131", "99999999 YYYYMMDD"],
    ["Q1 report", "A9 ‹6›"],
    ["ábc  x_y", "‹8›"],
    ["", ""],
  ])("%j becomes %j", (text, masked) => {
    expect(maskUiText(text)).toBe(masked);
  });

  it("keeps nothing a person or a report wrote", () => {
    const screen = [
      "Dana Levi",
      "dana.levi@example.com",
      "Account 12-345678",
      "IL0011234567",
      "Deposit 48,250.75 ₪ on 03/11/2024",
      "Salary from Acme Ltd, ref 998877",
      "דנה לוי 052-1234567",
      "2024-11-03 09:15",
    ].join("\n");
    const out = maskUiText(screen);
    for (const secret of [
      "Dana",
      "Levi",
      "dana",
      "example",
      "345678",
      "1234567",
      "48,250",
      "250.75",
      "2024",
      "Acme",
      "998877",
      "דנה",
      "לוי",
      "052",
      "09:15",
    ]) {
      expect(out).not.toContain(secret);
    }
    // Every digit left is a 9 (a length marker's own digits aside).
    expect(out.replace(/‹\d+›/g, "")).not.toMatch(/[0-8]/);
  });

  it("does not keep a short word, even an app word of one or two letters", () => {
    expect(uiVocabulary().has("Or")).toBe(false);
    expect([...uiVocabulary()].every((w) => w.length > 2 && !/\d/.test(w))).toBe(true);
  });

  it("hides characters that can spell a name without being letters", () => {
    expect(maskText("ⓓⓐⓝⓐ", new Set())).toBe("‹4›");
  });

  it("counts the rest of a very long text", () => {
    const out = maskText(`${"9".repeat(5000)} ${"x".repeat(120)}`, new Set());
    expect(out.endsWith("‹121›")).toBe(true);
  });

  it("masks times, impossible dates and odd numerals by shape", () => {
    expect(maskText("31/02/2024 13:5 9:05:07 20241399 ٣٤٥ 5½ 12_3", new Set())).toBe(
      "99/99/9999 99:9 H:MM:SS 99999999 999 9A 99_9",
    );
    expect(maskText("2024-02-30 10:00:00.123+02:00 1.5.2024 2024/5/6 3-4-24", new Set())).toBe(
      "9999-99-99 10:00:00.123+02:00 D.M.YYYY YYYY/M/D D-M-YY".replace(
        "10:00:00.123+02:00",
        "99:99:99.999+99:99",
      ),
    );
  });
});

describe("helpers", () => {
  it("normalizes quotes and spaces like the server", () => {
    expect(normalizeText("  a“b” ׳c׳\n d ")).toBe("a\"b\" 'c' d");
  });

  it("never cuts a length marker in two", () => {
    expect(clip("abc", 5)).toBe("abc");
    expect(clip("ab‹123›", 6)).toBe("ab");
    expect(clip("ab‹123› x", 8)).toBe("ab‹123› ");
  });
});
