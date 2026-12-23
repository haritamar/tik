import { readFileSync } from "node:fs";

import type { Page } from "@playwright/test";

import sample from "../src/connector/view/sample.json" with { type: "json" };
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// The built view of staged rows (dist/connector/staged-rows.html) as an assistant shows it: in a
// frame with no origin of its own and the strictest policy of MCP Apps, on a narrow chat, with a
// stand-in for the assistant's side of the protocol. Each project has its language and theme.

// What the MCP Apps specification sets when a page asks for nothing.
const POLICY =
  "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data:; media-src 'self' data:; connect-src 'none'";

interface Asked {
  opened: string[];
  methods: string[];
}

async function show(page: Page, language: "he" | "en", theme: string, result: object) {
  const html = readFileSync("dist/connector/staged-rows.html", "utf-8").replace(
    "<head>",
    () => `<head><meta http-equiv="Content-Security-Policy" content="${POLICY}">`,
  );
  await page.setContent(
    `<!doctype html><body style="margin:0"><iframe title="view" sandbox="allow-scripts"
      style="border:0;width:100%;height:80px"></iframe></body>`,
  );
  await page.evaluate(
    ({ html, locale, theme, result }) => {
      const frame = document.querySelector("iframe");
      if (!frame) throw new Error("no frame");
      const asked: Asked = { opened: [], methods: [] };
      Object.assign(window, { asked });
      const say = (message: object) =>
        frame.contentWindow?.postMessage({ jsonrpc: "2.0", ...message }, "*");
      window.addEventListener("message", ({ source, data }) => {
        if (source !== frame.contentWindow) return;
        const { id, method, params } = data as {
          id?: number;
          method: string;
          params: { height: number; url: string };
        };
        asked.methods.push(method);
        if (method === "ui/initialize")
          say({ id, result: { protocolVersion: "2026-01-26", hostContext: { theme, locale } } });
        if (method === "ui/notifications/initialized") {
          say({ method: "ui/notifications/tool-input", params: { arguments: {} } });
          say({ method: "ui/notifications/tool-result", params: result });
        }
        if (method === "ui/notifications/size-changed")
          frame.style.height = `${String(params.height)}px`;
        if (method === "ui/open-link") {
          asked.opened.push(params.url);
          say({ id, result: {} });
        }
      });
      frame.srcdoc = html;
    },
    { html, locale: language === "he" ? "he-IL" : "en-US", theme, result },
  );
  return page.frameLocator("iframe");
}

for (const width of [340, 700]) {
  test(`shows the rows and opens the file in tik (${String(width)} wide)`, async ({
    page,
  }, info) => {
    const [language, theme] = info.project.name.split("-") as ["he" | "en", string];
    const s = language === "en" ? en : he;
    await page.setViewportSize({ width, height: 900 });
    const own = structuredClone({ ...sample._meta["tik/rows"], language });
    // The longest amount a row can have.
    Object.assign(own.rows[0] ?? {}, { amount: "123456789012345.12345678" });
    const view = await show(page, language, theme, { ...sample, _meta: { "tik/rows": own } });

    const words = s.connector.preview;
    await expect(view.getByText(words.waiting)).toBeVisible();
    const table = view.getByRole("table", { name: s.data.added.rowsTitle });
    await expect(table.getByText("01/03 Rent for March 5,000.00")).toBeVisible();
    await expect(table.getByText("<b>05/03</b>")).toBeVisible();
    await expect(table.getByText(words.alike)).toBeVisible();
    await expect(table.getByText(s.data.added.notReadMark)).toBeVisible();
    await expect(view.getByText(words.notes.compared_in_tik)).toBeVisible();
    // No text is missing from the built page (a missing one shows as its key).
    await expect(view.getByText(/(connector|data|notes)\.[a-z]/)).toHaveCount(0);
    const root = view.locator("html");
    await expect(root).toHaveAttribute("dir", language === "he" ? "rtl" : "ltr");
    await expect(root).toHaveAttribute("data-mantine-color-scheme", theme);
    // Nothing scrolls sideways, and the frame is as tall as what it shows.
    await expect
      .poll(() =>
        root.evaluate((e) => [e.scrollWidth <= e.clientWidth, e.scrollHeight <= e.clientHeight]),
      )
      .toEqual([true, true]);

    await view.getByRole("button", { name: words.open }).click();
    const asked = () => page.evaluate(() => (window as unknown as { asked: Asked }).asked);
    await expect
      .poll(async () => (await asked()).opened)
      .toEqual([sample.structuredContent.approve_at]);
    // It shows only: it never asks the assistant to call a tool.
    expect(new Set((await asked()).methods)).toEqual(
      new Set([
        "ui/initialize",
        "ui/notifications/initialized",
        "ui/notifications/size-changed",
        "ui/open-link",
      ]),
    );
  });
}
