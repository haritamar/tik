import { readFileSync } from "node:fs";
import { join } from "node:path";
import { runInNewContext } from "node:vm";

import { beforeEach, describe, expect, it, vi } from "vitest";

import { createI18n } from "../i18n";
import en from "../i18n/en.json";
import he from "../i18n/he.json";

// The service worker, run as the browser would: its source with a stand-in for its global scope.

const source = readFileSync(join(__dirname, "..", "..", "public", "sw.js"), "utf8");

type Handler = (event: Record<string, unknown>) => void;

let handlers: Record<string, Handler>;
let tabs: Record<"focus" | "postMessage", ReturnType<typeof vi.fn>>[];
const shown = vi.fn<(title: string, options: Record<string, unknown>) => Promise<void>>();
const openWindow = vi.fn<(page: string) => Promise<null>>();

beforeEach(() => {
  handlers = {};
  tabs = [];
  shown.mockClear();
  openWindow.mockClear();
  const self = {
    addEventListener: (name: string, handler: Handler) => {
      handlers[name] = handler;
    },
    registration: { showNotification: shown },
    clients: { matchAll: () => Promise.resolve(tabs), openWindow },
  };
  runInNewContext(source, { self });
});

function tab(focus: () => Promise<unknown> = () => Promise.resolve()) {
  const made = {
    focus: vi.fn(focus),
    postMessage: vi.fn(),
  };
  tabs.push(made);
  return made;
}

async function fire(name: string, event: Record<string, unknown>) {
  let work: unknown;
  handlers[name]?.({ ...event, waitUntil: (p: unknown) => (work = p) });
  await work;
}

const push = (message: unknown) => fire("push", { data: { json: () => message } });

describe("the service worker", () => {
  it("has no part in loading the app", () => {
    expect(Object.keys(handlers).sort()).toEqual([
      "activate",
      "install",
      "notificationclick",
      "push",
    ]);
  });

  it.each([
    ["en", en, "ltr"],
    ["he", he, "rtl"],
  ] as const)("says it in the reader's language (%s), as the locale file does", async (...c) => {
    const [lang, words, dir] = c;
    const pages = {
      approval_waiting: "/#/settings",
      updates_failing: "/#/data",
      invited: "/#/",
      invitation_accepted: "/#/settings",
    };
    const { other } = words.notifications.words;
    const told = Object.fromEntries(
      Object.entries(words.notifications.words).filter(
        ([code]) => code !== "other" && !code.startsWith("summary_"),
      ),
    );
    expect(Object.keys(told).sort()).toEqual(Object.keys(pages).sort());
    for (const [code, page] of Object.entries(pages)) {
      await push({ code, lang });
      expect(shown.mock.lastCall?.[0]).toBe(told[code]);
      expect(shown.mock.lastCall?.[1]).toMatchObject({
        lang,
        dir,
        tag: code,
        renotify: true,
        data: { page },
      });
    }
    const { t } = createI18n(lang);
    for (const count of [1, 2, 3, 10, 11, 20, 100]) {
      await push({ code: "summary", lang, count });
      expect(shown.mock.lastCall?.[0]).toBe(t("notifications.words.summary", { count }));
      expect(shown.mock.lastCall?.[1]).toMatchObject({
        tag: "summary",
        data: { page: "/#/data" },
      });
    }
    await push({ code: "from_a_newer_version", lang });
    expect(shown.mock.lastCall?.[0]).toBe(other);
    expect(shown.mock.lastCall?.[1]).toMatchObject({ data: { page: "/" } });
  });

  it("shows something also for a message it can't read", async () => {
    await fire("push", { data: null });
    await push({ code: "toString", lang: "constructor" });
    await push({ code: "summary", lang: "he" });
    expect(shown.mock.calls.map(([title]) => title)).toEqual([
      he.notifications.words.other,
      he.notifications.words.other,
      he.notifications.words.other,
    ]);
  });

  it("tells an open page, so it reads its list again", async () => {
    const open = tab();
    await push({ code: "approval_waiting", lang: "en" });
    expect(open.postMessage).toHaveBeenCalledWith({ notification: "approval_waiting" });
  });

  describe("a tap", () => {
    const close = vi.fn();
    const tap = (data: unknown = { page: "/#/settings" }) =>
      fire("notificationclick", { notification: { close, data } });

    it("opens the page in a new window when tik isn't open", async () => {
      await tap();
      expect(close).toHaveBeenCalled();
      expect(openWindow).toHaveBeenCalledWith("/#/settings");
    });

    it("goes there in the open one", async () => {
      const open = tab();
      await tap();
      expect(open.postMessage).toHaveBeenCalledWith({ open: "/#/settings" });
      expect(open.focus).toHaveBeenCalled();
      expect(openWindow).not.toHaveBeenCalled();
    });

    it("says which portfolio it is about, also in a new window", async () => {
      await push({ code: "summary", lang: "en", count: 3, portfolio: 7 });
      const [title, { data }] = shown.mock.lastCall ?? ["", {}];
      expect(title).toBe("tik has 3 things waiting for you"); // the text doesn't
      await tap(data);
      expect(openWindow).toHaveBeenCalledWith("/#/data?portfolio=7");
      const open = tab();
      await tap(data);
      expect(open.postMessage).toHaveBeenCalledWith({ open: "/#/data", portfolio: 7 });
      expect(openWindow).toHaveBeenCalledTimes(1);
    });

    it("names no portfolio when the message doesn't", async () => {
      await push({ code: "summary", lang: "en", count: 1 });
      await tap(shown.mock.lastCall?.[1].data);
      expect(openWindow).toHaveBeenCalledWith("/#/data");
    });

    it("opens a new one when the open one can't be used", async () => {
      tab(() => Promise.reject(new TypeError("closed")));
      await tap();
      expect(openWindow).toHaveBeenCalledWith("/#/settings");
    });
  });
});
