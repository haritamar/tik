import path from "node:path";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// A property added on its page, through the real backend, in a portfolio of this test's own on the
// import server: the empty page, the form, the card with its years, then a phone.
test.use({ baseURL: origin(PORTS.import) });

test("a property is added, valued and shown by year", async ({ page }, info) => {
  const locale = info.project.use.locale === "en-US" ? "en" : "he";
  const all = locale === "en" ? en : he;
  const s = all.realEstate;
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("real estate", info), locale },
  });
  expect(created.ok()).toBe(true);
  const { id } = (await created.json()) as { id: number };
  await ownUser(page, locale);
  await page.addInitScript((portfolio) => {
    localStorage.setItem("tik-portfolio", portfolio);
  }, String(id));
  await page.goto("/");
  await page.getByRole("link", { name: all.nav.realEstate, exact: true }).click();
  await expect(page.getByText(s.empty)).toBeVisible();

  await page.getByRole("button", { name: s.add }).click();
  const form = page.getByRole("dialog", { name: s.form.addTitle });
  await form.getByLabel(s.form.name).first().fill("Example Street 1");
  await form.getByRole("radio", { name: s.use.rented }).check();
  await form.getByRole("radio", { name: s.form.bought }).check();
  await form.getByLabel(s.form.boughtDate).fill("2022-01-01");
  await form.getByLabel(s.form.price.replace("{{currency}}", "₪")).fill("1000000");
  await form.getByLabel(s.form.costAmount.replace("{{n}}", "1")).fill("50,000");
  await form.getByRole("combobox", { name: s.form.city }).fill("Haifa");
  await form.getByRole("button", { name: s.form.save }).click();
  await expect(form).toBeHidden();

  const card = page.getByRole("region", { name: "Example Street 1" });
  await expect(card.getByText(/₪/).first()).toContainText("1,000,000");
  // An address in Latin letters keeps its own direction on a Hebrew page.
  await expect(card.locator('bdi[dir="auto"]')).toHaveCSS("direction", "ltr");
  const bought = card
    .getByRole("row")
    .filter({ has: page.getByRole("rowheader", { name: "2022", exact: true }) });
  await expect(bought).toContainText("4.8%"); // the costs of buying: 50,000 of 1,050,000

  await card.getByRole("button", { name: s.actions.value }).click();
  const values = page.getByRole("dialog");
  await values.getByLabel(s.values.date).fill("2022-12-31");
  await values.getByLabel(s.values.amount.replace("{{currency}}", "₪")).fill("1155000");
  await values.getByRole("button", { name: s.values.add }).click();
  await expect(values.getByRole("listitem")).toHaveCount(2);
  await page.keyboard.press("Escape");
  await expect(bought).toContainText("+10.0%");

  // A trial of another value: shown beside today's figures, and saved nowhere.
  await card
    .getByRole("button", { name: s.actions.tryOf.replace("{{name}}", "Example Street 1") })
    .click();
  const trial = page.getByRole("dialog");
  await trial.getByRole("radio", { name: s.trial.byBelow }).check();
  await trial.getByLabel(s.trial.below).fill("20");
  await trial.getByRole("button", { name: s.trial.show }).click();
  await expect(trial.locator('[data-fb="trial-gain"]')).toContainText("250,000");
  await trial.getByRole("radio", { name: s.trial.byValue }).check();
  await trial.getByLabel(s.values.amount.replace("{{currency}}", "₪")).fill("1355000");
  await trial.getByRole("button", { name: s.trial.show }).click();
  const value = trial.getByRole("row", { name: s.trial.value });
  await expect(value).toContainText("1,155,000");
  await expect(value).toContainText("200,000");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(trial.locator('[data-fb="trial-chart"] path').first()).toBeAttached();
  expect(await trial.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0);
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.keyboard.press("Escape");
  await expect(trial).toBeHidden();
  await expect(card.getByText(/₪/).first()).toContainText("1,155,000");

  // An estimate from sales: the size first, then three sales, one asked about.
  await card
    .getByRole("button", { name: s.actions.editOf.replace("{{name}}", "Example Street 1") })
    .click();
  const details = page.getByRole("dialog", { name: s.form.editTitle });
  await details.getByLabel(s.form.sqm).fill("70");
  await details
    .getByLabel(s.form.nadlan)
    .fill("https://www.nadlan.gov.il/?view=address&id=1&page=rent");
  await details.getByLabel(s.form.land.block, { exact: true }).fill("10002");
  await details.getByLabel(s.form.land.parcel, { exact: true }).fill("11");
  await details.getByRole("button", { name: s.form.save }).click();
  await expect(details).toBeHidden();
  await expect(card.getByRole("link", { name: s.sales.link.address })).toHaveAttribute(
    "href",
    "https://www.nadlan.gov.il/?view=address&id=1&page=deals",
  );
  await card.getByRole("button", { name: s.actions.value }).click();
  await values.getByRole("button", { name: s.sales.open }).click();
  for (const [i, price] of ["1100000", "1200000", "2600000"].entries()) {
    const sale = values.getByRole("group", {
      name: s.sales.sale.replace("{{n}}", String(i + 1)),
      exact: true,
    });
    await sale.getByLabel(s.sales.fields.date).fill("2023-05-01");
    await sale.getByLabel(s.sales.fields.sqm).fill("70");
    await sale.getByLabel(s.sales.fields.price.replace("{{currency}}", "₪")).fill(price);
  }
  await values.getByRole("button", { name: s.sales.check }).click();
  const saveSales = values.getByRole("button", { name: s.sales.save });
  await expect(saveSales).toBeDisabled();
  await values.getByRole("checkbox").check();
  await saveSales.click();
  await expect(values).toBeHidden();
  await expect(card.getByText(/₪/).first()).toContainText("1,200,000");

  // The same form from the Tax Authority's file: its ten rows are six sales, two asked about.
  await card.getByRole("button", { name: s.actions.value }).click();
  await values.getByRole("button", { name: s.sales.open }).click();
  await values
    .locator('input[type="file"]')
    .setInputFiles(path.join(import.meta.dirname, "../../backend/tests/synthetic/tax_deals.xls"));
  const sixth = s.sales.sale.replace("{{n}}", "6");
  await expect(values.getByRole("group", { name: sixth, exact: true })).toBeVisible();
  // The one in the same building comes first.
  const near = `${s.sales.sale.replace("{{n}}", "1")} · ${s.sales.sameBuilding}`;
  await expect(values.getByRole("group", { name: near })).toContainText("10002-0011-009");
  await values.getByRole("button", { name: s.sales.check }).click();
  await expect(values.getByText(/1,470,000/)).toBeVisible();
  await expect(values.getByRole("checkbox")).toHaveCount(2);
  await page.keyboard.press("Escape");
  await expect(values).toBeHidden();

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(card.getByRole("table")).toHaveCount(0);
  await card.getByRole("button", { name: s.years.help }).click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.getByRole("button", { name: new RegExp(all.nav.more) }).click();
  const more = page.getByRole("dialog", { name: all.nav.more });
  await expect(more.getByRole("link", { name: all.nav.realEstate })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(more).toBeHidden();

  await card
    .getByRole("button", { name: s.actions.editOf.replace("{{name}}", "Example Street 1") })
    .click();
  const edit = page.getByRole("dialog", { name: s.form.editTitle });
  await edit.getByRole("button", { name: s.form.delete }).click();
  await expect(edit).toContainText(s.form.deleteAsk.replace("{{name}}", "Example Street 1"));
  await edit.getByRole("button", { name: s.form.deleteYes, exact: true }).click();
  await expect(page.getByText(s.empty)).toBeVisible();
});
