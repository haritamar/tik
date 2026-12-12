import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// A second portfolio from the header's menu, through the real backend. Creating portfolios
// writes to the database, so this runs on the import server (fresh each run), with names of
// its own per project.
test.use({ baseURL: origin(PORTS.import) });

for (const phone of [false, true]) {
  test(`from one portfolio, the header's menu creates another and opens its Data page${phone ? " (phone)" : ""}`, async ({
    page,
  }, info) => {
    const language = info.project.name.startsWith("en") ? "en" : "he";
    const s = language === "en" ? en : he;
    const first = portfolioName(phone ? "first phone" : "first", info);
    // Long on the phone: the name is cut short there, so the menu's button stays clickable.
    const second = portfolioName(phone ? "second, with a long name, phone" : "second", info);
    if (phone) await page.setViewportSize({ width: 390, height: 844 });

    const created = await page.request.post("/api/portfolios", {
      headers: CSRF,
      data: { name: first, locale: language },
    });
    expect(created.ok()).toBe(true);
    const portfolio = (await created.json()) as { id: number };
    await ownUser(page, language);
    await page.addInitScript(
      ([id, lang]) => {
        localStorage.setItem("tik-portfolio", id);
        localStorage.setItem("tik-language", lang);
      },
      [String(portfolio.id), language] as const,
    );
    await page.goto("/");

    await page
      .getByRole("button", { name: s.header.portfolioShown.replace("{{name}}", first) })
      .click();
    await page.getByRole("menuitem", { name: s.header.newPortfolio }).click();
    const dialog = page.getByRole("dialog", { name: s.data.newPortfolio.title });
    await dialog.getByLabel(s.data.newPortfolio.name).fill(second);
    await dialog.getByRole("button", { name: s.data.newPortfolio.create }).click();

    await expect(dialog).toBeHidden();
    await expect(page).toHaveURL(/#\/data$/);
    await expect(page.getByRole("heading", { name: s.data.add.title })).toBeVisible();
    const switcher = page.getByRole("button", {
      name: s.header.portfolioShown.replace("{{name}}", second),
    });
    await switcher.click();
    await expect(page.getByRole("menuitem", { name: first, exact: true })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: second, exact: true })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });
}
