import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";
import { ownUser } from "./user";

// A property's values an assistant prepared, through the real backend and on a phone: e2e/seed.py
// gives each language a portfolio with a property (a purchase and an appraisal) and a batch of
// three values that waits, the first of the kind and day of that appraisal. The person leaves it
// out, saves the rest, and finds them in the property's values.
// It changes the seeded server's data, in a portfolio of its own per language.
test.use({ baseURL: origin(PORTS.seeded), viewport: { width: 390, height: 844 } });

const SOURCE = "Appraisal for the bank, email of 03/05 with a rather long description of its own";
const PROPERTY = "Example Street 1";
const PORTFOLIOS = { he: "Assistant values he", en: "Assistant values en" } as const;

async function noSidewaysScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
}

test("leave out one of a property's values an assistant prepared, and save the rest", async ({
  page,
}, info) => {
  test.skip(!info.project.name.endsWith("-light"), "changes the seeded data once per language");
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const all = language === "en" ? en : he;
  const s = all.data;
  const v = s.addedValues;
  const kinds = all.realEstate.values.kinds;

  const found = await page.request.get("/api/portfolios");
  const portfolios = (await found.json()) as { id: number; name: string }[];
  const id = portfolios.find((p) => p.name === PORTFOLIOS[language])?.id;
  if (id === undefined) throw new Error("the seed has no such portfolio");
  await ownUser(page, language);
  await page.addInitScript(
    ([portfolio, lang]) => {
      localStorage.setItem("tik-portfolio", portfolio);
      localStorage.setItem("tik-language", lang);
    },
    [String(id), language] as const,
  );
  await page.goto("/#/data");

  const card = page.getByRole("article", { name: SOURCE });
  await expect(card.getByText(SOURCE)).toBeVisible();
  const values = card.getByRole("list", { name: v.title });
  await expect(values.getByRole("listitem")).toHaveCount(3);
  const value = (n: number) =>
    values.getByRole("listitem", { name: v.value.replace("{{number}}", String(n)) });
  // Each value with what it is, and the words of the document.
  await expect(value(1).getByText("Market value on 10/03/2024: 1,180,000")).toBeVisible();
  await expect(value(2).getByText(kinds.tax_assessment)).toBeVisible();
  await expect(value(2).getByText("06/2024", { exact: true })).toBeVisible();
  await expect(value(3).getByText(/1,250,000/)).toBeVisible();
  // The property has a value of the first one's kind and day: saving waits for an answer.
  const there = value(1).getByText(/1,150,000/);
  await expect(there).toBeVisible();
  await expect(card.getByText(v.correctLine)).toBeVisible();
  const save = card.getByRole("button", { name: s.import.confirm });
  await expect(save).toBeDisabled();
  await noSidewaysScroll(page);

  await value(1)
    .getByRole("button", { name: v.leaveOutLabel.replace("{{number}}", "1") })
    .click();
  await expect(value(1).getByText(v.leftOut, { exact: true })).toBeVisible();
  await expect(there).toBeHidden();
  await noSidewaysScroll(page);

  await expect(save).toBeEnabled();
  await save.click();
  await expect(card).toBeHidden();
  await expect(page.getByText(s.add.savedValues.replace("{{account}}", PROPERTY))).toBeVisible();
  await noSidewaysScroll(page);

  // The two that were kept are the property's own now, and its appraisal stayed as it was.
  await page.goto("/#/real-estate");
  const home = page.getByRole("region", { name: PROPERTY });
  await home.getByRole("button", { name: all.realEstate.actions.value }).click();
  const dialog = page.getByRole("dialog", {
    name: all.realEstate.values.title.replace("{{name}}", PROPERTY),
  });
  const items = dialog.getByRole("listitem");
  await expect(items).toHaveCount(4);
  await expect(items.nth(0)).toContainText("1,250,000");
  await expect(items.nth(0)).toContainText(kinds.known_value);
  await expect(items.nth(0)).toContainText("01/02/2025");
  await expect(items.nth(1)).toContainText("1,200,000");
  await expect(items.nth(1)).toContainText(kinds.tax_assessment);
  await expect(items.nth(1).getByText("06/2024", { exact: true })).toBeVisible(); // no day
  await expect(items.nth(2)).toContainText("1,150,000");
  await expect(items.nth(2)).toContainText(kinds.appraisal);
  await expect(items.nth(2)).toContainText("10/03/2024");
  await expect(items.nth(3)).toContainText("1,000,000");
  await noSidewaysScroll(page);
  // The dialog scrolls inside itself, so the page's own width says nothing about it.
  expect(await dialog.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
});
