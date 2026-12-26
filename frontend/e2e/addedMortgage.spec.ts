import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";
import { ownUser } from "./user";

// A mortgage's yearly statement an assistant prepared, through the real backend and on a phone:
// e2e/seed.py gives each language a portfolio with a property and a statement of two loans that
// waits. The person checks it, saves it, finds what is owed on the property's card, and removes the
// document again. It changes the seeded server's data, in a portfolio of its own per language.
test.use({ baseURL: origin(PORTS.seeded), viewport: { width: 390, height: 844 } });

const SOURCE = "Yearly mortgage statement of 2023, with a rather long description of its own";
const PROPERTY = "Example Street 2";
const LOANS = ["12-3456789-01", "12-3456789-02"] as const;
const PORTFOLIOS = { he: "Assistant mortgage he", en: "Assistant mortgage en" } as const;

async function noSidewaysScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
}

test("save a mortgage's statement an assistant prepared, see what is owed, then remove it", async ({
  page,
}, info) => {
  test.skip(!info.project.name.endsWith("-light"), "changes the seeded data once per language");
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const all = language === "en" ? en : he;
  const s = all.data;
  const m = s.addedMortgage;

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

  // Nothing is owed on the property while the statement only waits.
  const home = page.getByRole("region", { name: PROPERTY });
  const owed = home.locator('[data-fb="property-owed"]');
  const label = home.getByText(all.property.mortgagePrepared);
  await page.goto("/#/real-estate");
  await expect(home).toBeVisible();
  await expect(home.getByText(/1,000,000/).first()).toBeVisible();
  await expect(owed).toHaveCount(0);

  await page.goto("/#/data");
  const card = page.getByRole("article", { name: SOURCE });
  await expect(card.getByText(SOURCE)).toBeVisible();
  // Each loan with its payments, what they were made of and what is owed.
  const loan = (number: string) =>
    card.getByRole("region", { name: m.loan.replace("{{number}}", number) });
  const group = (number: string, title: string) =>
    loan(number).getByRole("group", { name: title.replace("{{year}}", "2023") });
  // The figures themselves: the document's words under them say the amounts too.
  const figure = (number: string, title: string, amount: string) =>
    group(number, title).getByRole("definition").filter({ hasText: amount }).last();
  for (const number of LOANS) await expect(loan(number)).toBeVisible();
  await expect(figure(LOANS[0], m.groups.payments, "18,000")).toBeVisible();
  await expect(figure(LOANS[0], m.groups.parts, "12,000")).toBeVisible();
  await expect(figure(LOANS[0], m.groups.owed, "388,000")).toBeVisible();
  await expect(figure(LOANS[1], m.groups.owed, "200,000")).toBeVisible();
  await expect(card.getByText(m.correctLine)).toBeVisible();
  await noSidewaysScroll(page);

  // The document's own words, which open under each group.
  const words = group(LOANS[0], m.groups.owed);
  await words.getByText(m.words).click();
  await expect(words.getByText(/The line of owed in the bank's table/)).toBeVisible();
  await noSidewaysScroll(page);

  await card.getByRole("button", { name: s.import.confirm }).click();
  await expect(card).toBeHidden();
  await expect(page.getByText(s.add.savedMortgage.replace("{{account}}", PROPERTY))).toBeVisible();
  await noSidewaysScroll(page);

  // The property's card says what is owed on both loans, and that an assistant read it.
  await page.goto("/#/real-estate");
  await expect(owed).toContainText("588,000");
  await expect(owed).toContainText("31/12/2023");
  await expect(label).toBeVisible();
  await noSidewaysScroll(page);

  // Removed under "Added by assistants", after seeing what that does.
  await page.goto("/#/data");
  const saved = page.getByRole("region", { name: s.added.saved.title });
  const item = saved.getByRole("listitem").filter({ hasText: SOURCE });
  await expect(item).toBeVisible();
  await noSidewaysScroll(page);
  await item.getByRole("button", { name: m.saved.remove }).click();
  await expect(
    item.getByText(
      m.saved.confirm.replace("{{first}}", "01/01/2023").replace("{{last}}", "31/12/2023"),
    ),
  ).toBeVisible();
  await noSidewaysScroll(page);
  await item.getByRole("button", { name: m.saved.yes }).click();
  await expect(saved.getByText(s.added.saved.removed)).toBeVisible();
  await expect(item).toHaveCount(0);
  await noSidewaysScroll(page);

  await page.goto("/#/real-estate");
  await expect(home.getByText(/1,000,000/).first()).toBeVisible();
  await expect(owed).toHaveCount(0);
  await expect(label).toHaveCount(0);
});
