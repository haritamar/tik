import { readFileSync } from "node:fs";

import type { Page, TestInfo } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// Several files uploaded together are read by the server in the background: reloading the page
// right after the upload loses nothing, and every file ends staged (or failed, as it warrants).

const SYNTHETIC = "../backend/tests/synthetic";
test.use({ baseURL: origin(PORTS.import) });
// A file's account belongs to one portfolio on this server, so a second attempt could not pass.
test.describe.configure({ retries: 0 });

async function openData(page: Page, info: TestInfo) {
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("queue", info), locale: "en" },
  });
  expect(created.ok()).toBe(true);
  const portfolio = (await created.json()) as { id: number };
  await ownUser(page, "en");
  await page.addInitScript((id) => {
    localStorage.setItem("tik-portfolio", id);
    localStorage.setItem("tik-language", "en");
  }, String(portfolio.id));
  await page.goto("/#/data");
}

test("files uploaded together are read in the background, and a reload loses none", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "en-light", "imported once per run");
  const s = en.data;
  await openData(page, info);

  const reports = ["otsar_holdings.xlsx", "excellence_holdings.xlsx", "otsar_statement.xls"];
  // The server holds a file once its upload is answered: count the answers before reloading.
  let sent = 0;
  page.on("response", (r) => {
    if (r.request().method() === "POST" && new URL(r.url()).pathname === "/api/imports") sent += 1;
  });
  await page.getByLabel(s.add.pick).setInputFiles([
    ...reports.map((name) => ({
      name,
      mimeType: "application/octet-stream",
      buffer: readFileSync(`${SYNTHETIC}/${name}`),
    })),
    { name: "notes.csv", mimeType: "text/csv", buffer: Buffer.from("nothing a report has\n") },
  ]);
  await expect.poll(() => sent).toBe(4);
  await page.reload();

  // Every report ends as a card to confirm, and the one that isn't a report as a failure.
  for (const name of reports) {
    await expect(page.getByRole("article", { name })).toBeVisible({ timeout: 30_000 });
  }
  await expect(page.getByText("Reading your files")).toBeHidden();
  const failed = page.getByRole("alert").filter({ hasText: "notes.csv" });
  await expect(failed).toBeVisible();

  // The failure comes from the server's list: it is still there after another reload, until dismissed.
  await page.reload();
  await expect(failed).toBeVisible();
  await failed.getByRole("button", { name: s.add.dismissFailed }).click();
  await expect(failed).toBeHidden();
});
