import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// Settings through the real backend, on the import server (it writes): a portfolio with one
// account, renamed, moved to another group and given another expected report, and one tik fetches,
// whose reports it stops saving by themselves.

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
  const fetched = await page.request.post("/api/accounts", {
    headers,
    data: { institution: "kraken", display_name: "Coins" },
  });
  expect(fetched.ok()).toBe(true);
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

  // Only the account tik fetches has the switch, on until someone turns it off.
  const autoSave = page.getByRole("switch", {
    name: s.autoSaveLabel.replace("{{name}}", "Coins"),
  });
  await expect(autoSave).toBeChecked();
  await autoSave.click();
  await expect(autoSave).not.toBeChecked();
  await expect(autoSave).toBeEnabled(); // the save is done

  // Saved on the server.
  const accounts = (await (await page.request.get("/api/accounts", { headers })).json()) as {
    display_name: string;
    group: string;
    cadence: string;
    auto_save_fetches: boolean | null;
  }[];
  expect(accounts).toEqual([
    expect.objectContaining({
      display_name: "Long-term broker",
      group: "retirement",
      cadence: "quarterly",
      auto_save_fetches: null,
    }),
    expect.objectContaining({ display_name: "Coins", auto_save_fetches: false }),
  ]);

  await expect(page.getByText(s.cpiConventions.known)).toBeVisible();
  await expect(page.getByText(s.readWrite)).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});

test("settings: what the rebuild says before it is pressed, to an admin", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "en-light", "writes once per run");
  const s = en.settings.rebuild;
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("rebuild", info), locale: "en" },
  });
  const portfolio = (await created.json()) as { id: number };
  await page.route("**/api/me", (route) =>
    route.fulfill({
      json: {
        id: 1,
        email: "local@tik.invalid",
        name: "local",
        locale: "en",
        is_local: true,
        is_admin: true,
      },
    }),
  );
  await page.addInitScript((id) => {
    localStorage.setItem("tik-portfolio", id);
    localStorage.setItem("tik-language", "en");
  }, String(portfolio.id));
  await page.goto("/#/settings");

  // This server's database is a SQLite file, so a backup is promised, and a portfolio with no
  // files has nothing to look at first.
  const card = page.getByRole("region", { name: s.title });
  await expect(card.getByText(s.noteBackup)).toBeVisible();
  await expect(card.getByLabel(en.app.loading)).toHaveCount(0);
  await expect(card.getByText(s.before, { exact: true })).toHaveCount(0);

  // With something to look at, it is there before the button is pressed.
  await page.route("**/api/health/rebuild", (route) =>
    route.fulfill({
      json: [
        {
          level: "warning",
          code: "raw_file_missing",
          params: { file: "march.xlsx", account: "Broker" },
          text: "x",
        },
      ],
    }),
  );
  await page.reload();
  const notes = card.getByRole("region", { name: s.before });
  await expect(notes).toContainText("march.xlsx (Broker) is missing");
  await expect(card.getByRole("button", { name: s.button })).toBeEnabled();
});
