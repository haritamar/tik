import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// Settings through the real backend, on the import server (it writes): a portfolio with one
// account, renamed, moved to another group and given another expected report.

const BASE = origin(PORTS.import);

test.use({ baseURL: BASE });

test("settings: display, an account's edits and the app's own settings", async ({ page }, info) => {
  test.skip(info.project.name !== "en-light", "writes once per run");
  const s = en.settings;
  await ownUser(page, "en");
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("settings", info), locale: "en" },
  });
  const portfolio = (await created.json()) as { id: number };
  const headers = { ...CSRF, "X-Tik-Portfolio": String(portfolio.id) };
  const made = await page.request.post("/api/accounts", {
    headers,
    data: { institution: "excellence", display_name: "Broker" },
  });
  expect(made.ok()).toBe(true);
  await page.addInitScript((id) => {
    localStorage.setItem("tik-portfolio", id);
    localStorage.setItem("tik-language", "en");
  }, String(portfolio.id));
  await page.goto("/#/settings");

  await expect(page.getByRole("heading", { name: s.title })).toBeVisible();
  // Members are for a hosted tik: this local one has none.
  await expect(page.getByText(s.members.title, { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: s.themes.dark, exact: true }).click();
  await expect(page.locator("html")).toHaveAttribute("data-mantine-color-scheme", "dark");

  await page.getByRole("button", { name: "Rename Broker" }).click();
  await page.getByRole("textbox", { name: "New name for Broker" }).fill("Long-term broker");
  await page.getByRole("button", { name: s.save }).click();
  await expect(page.getByText("Long-term broker")).toBeVisible();

  await page
    .getByRole("combobox", { name: "Group for Long-term broker" })
    .selectOption("retirement");
  await expect(page.getByText(s.groupSet)).toBeVisible();

  await page
    .getByRole("button", { name: "Change the expected report for Long-term broker" })
    .click();
  await page
    .getByRole("combobox", { name: "Expected report for Long-term broker" })
    .selectOption("quarterly");
  await page.getByRole("button", { name: s.done }).click();
  // The group and the expected report are both set by hand now.
  await expect(page.getByText(s.cadenceSet)).toHaveCount(2);

  // Saved on the server.
  const accounts = (await (await page.request.get("/api/accounts", { headers })).json()) as {
    display_name: string;
    group: string;
    cadence: string;
  }[];
  expect(accounts).toEqual([
    expect.objectContaining({
      display_name: "Long-term broker",
      group: "retirement",
      cadence: "quarterly",
    }),
  ]);

  await expect(page.getByText(s.cpiConventions.known)).toBeVisible();
  await expect(page.getByText(s.readWrite)).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
