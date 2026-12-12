import { readFileSync } from "node:fs";

import { origin, PORTS } from "../ports";
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";

// The Transactions page through the real backend: a synthetic Otsar report (cash outside the
// account) is imported into a fresh portfolio on the import server, then filtered and opened.
// An account number belongs to one portfolio, so the file is imported once per run.

// The second server in playwright.config.ts (IMPORT_PORT).
const BASE = origin(PORTS.import);
const FILE = "otsar_transactions.xls";

test.use({ baseURL: BASE });

test("an imported Otsar report: filter, open a row, and on a phone", async ({ page }, info) => {
  test.skip(info.project.name !== "he-light", "imported once per run");
  const s = he.transactions;

  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("transactions", info), locale: "he" },
  });
  expect(created.ok()).toBe(true);
  const portfolio = (await created.json()) as { id: number };
  const headers = { ...CSRF, "X-Tik-Portfolio": String(portfolio.id) };
  const upload = await page.request.post("/api/imports", {
    headers,
    multipart: {
      files: {
        name: FILE,
        mimeType: "application/vnd.ms-excel",
        buffer: readFileSync(`../backend/tests/synthetic/${FILE}`),
      },
    },
  });
  expect(upload.ok()).toBe(true);
  const [result] = (await upload.json()) as [{ staged: { id: number } | null }];
  expect(result.staged).not.toBeNull();
  const commit = await page.request.post(`/api/imports/${String(result.staged?.id)}/commit`, {
    headers,
  });
  expect(commit.ok()).toBe(true);

  await page.addInitScript((id) => {
    localStorage.setItem("tik-portfolio", id);
    localStorage.setItem("tik-language", "he");
  }, String(portfolio.id));
  await page.goto("/#/transactions");

  const list = page.getByRole("region", { name: s.title, exact: true });
  const table = list.getByRole("table");
  await expect(table.getByRole("row")).toHaveCount(8); // the header and the file's 7 rows
  await expect(page.getByText("שורות 1–7 מתוך 7")).toBeVisible();
  // At Otsar a buy is paid from the bank: money into the portfolio.
  await expect(table.getByText(s.badges.fromBank).first()).toBeVisible();
  const totals = page.getByRole("region", { name: s.sums.label });
  await expect(totals.getByText(s.sums.into)).toBeVisible();

  // Filter by type: one sale, and its chip.
  await page.getByLabel(s.type, { exact: true }).selectOption("SELL");
  await expect(table.getByRole("row")).toHaveCount(2);
  await expect(
    page.getByRole("button", { name: s.chip.remove.replace("{{label}}", he.data.types.SELL) }),
  ).toBeVisible();
  await table.getByRole("button", { name: /פתיחת פרטי התנועה/ }).click();
  await expect(table.getByText(s.why.outside)).toBeVisible();
  await expect(table.getByText(FILE)).toBeVisible();
  await table.getByRole("button", { name: /סגירת פרטי התנועה/ }).click();

  // Clear it, then search the report's own action text.
  await page.getByRole("button", { name: s.clearAll }).first().click();
  await expect(table.getByRole("row")).toHaveCount(8);
  await page.getByRole("searchbox", { name: s.search }).fill("דמי");
  await expect(table.getByRole("row")).toHaveCount(3);
  await page.getByRole("searchbox", { name: s.search }).fill("");

  // Only money into or out of the portfolio: at Otsar, every row of this file.
  await page.getByLabel(s.externalOnly).check();
  await expect(table.getByRole("row")).toHaveCount(8);

  // A phone: cards, the filters folded behind a button, nothing scrolls sideways.
  await page.setViewportSize({ width: 390, height: 844 });
  const filter = page.getByRole("button", { name: s.filterButtonCount.replace("{{count}}", "1") });
  await expect(filter).toBeVisible();
  await expect(list.getByRole("table")).toBeHidden();
  await expect(list.getByRole("listitem")).toHaveCount(7);
  await expect(page.getByRole("searchbox", { name: s.search })).toBeHidden();
  await filter.click();
  await expect(page.getByRole("searchbox", { name: s.search })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
