import { afterEach, describe, expect, it, vi } from "vitest";

import {
  applyDocumentLanguage,
  createI18n,
  DEFAULT_LANGUAGE,
  directionOf,
  isLanguage,
  LANGUAGE_KEY,
  rememberLanguage,
  storedLanguage,
} from ".";
import en from "./en.json";
import he from "./he.json";

const PLURAL = /_(zero|one|two|few|many|other)$/;

function keys(tree: object, prefix = ""): string[] {
  return Object.entries(tree).flatMap(([key, value]) =>
    typeof value === "object" && value !== null
      ? keys(value as object, `${prefix}${key}.`)
      : [`${prefix}${key.replace(PLURAL, "")}`],
  );
}

describe("locale files", () => {
  it("have the same keys in Hebrew and English (plural forms aside)", () => {
    expect(new Set(keys(he))).toEqual(new Set(keys(en)));
  });

  it("have no empty strings", () => {
    const values = (tree: object): unknown[] =>
      Object.values(tree).flatMap((v: unknown): unknown[] =>
        typeof v === "object" && v !== null ? values(v) : [v],
      );
    for (const value of [...values(he), ...values(en)]) expect(value).not.toBe("");
  });

  it("pluralise in Hebrew with its own forms", () => {
    const i18n = createI18n("he");
    expect(i18n.t("nav.openQuestions", { count: 1 })).toBe("שאלה פתוחה אחת");
    expect(i18n.t("nav.openQuestions", { count: 2 })).toBe("שתי שאלות פתוחות");
    expect(i18n.t("nav.openQuestions", { count: 4 })).toBe("4 שאלות פתוחות");
    const english = createI18n("en");
    expect(english.t("nav.openQuestions", { count: 1 })).toBe("1 open question");
    expect(english.t("nav.openQuestions", { count: 4 })).toBe("4 open questions");
  });
});

describe("language", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("defaults to Hebrew, right to left", () => {
    expect(DEFAULT_LANGUAGE).toBe("he");
    expect(storedLanguage()).toBe("he");
    expect(directionOf("he")).toBe("rtl");
    expect(directionOf("en")).toBe("ltr");
  });

  it("remembers the browser's choice and ignores junk", () => {
    rememberLanguage("en");
    expect(storedLanguage()).toBe("en");
    window.localStorage.setItem(LANGUAGE_KEY, "fr");
    expect(storedLanguage()).toBe("he");
    expect(isLanguage("en")).toBe(true);
    expect(isLanguage(3)).toBe(false);
  });

  it("survives blocked storage", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(storedLanguage()).toBe("he");
    expect(() => {
      rememberLanguage("en");
    }).not.toThrow();
  });

  it("sets lang and dir on <html>", () => {
    applyDocumentLanguage("en");
    expect(document.documentElement.lang).toBe("en");
    expect(document.documentElement.dir).toBe("ltr");
  });
});
