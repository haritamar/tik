import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// Feedback through the real backend, on the import server (it writes): pick a card in
// Settings, send a note, see it listed as open, take it back.

const BASE = origin(PORTS.import);

test.use({ baseURL: BASE });

test("feedback: pick a card, send a note, see it in Settings and delete it", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "en-light", "writes once per run");
  const f = en.feedback;
  await ownUser(page, "en");
  // Notes belong to the server's one local user, not to this test's portfolio: a failed
  // attempt may have left its note, which the exact lists below would meet.
  const left = (await (await page.request.get("/api/feedback/mine")).json()) as {
    feedback: { id: number }[];
  };
  for (const { id } of left.feedback) {
    expect((await page.request.delete(`/api/feedback/${String(id)}`, { headers: CSRF })).ok()).toBe(
      true,
    );
  }
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("feedback", info), locale: "en" },
  });
  const portfolio = (await created.json()) as { id: number };
  await page.addInitScript((id) => {
    localStorage.setItem("tik-portfolio", id);
    localStorage.setItem("tik-language", "en");
  }, String(portfolio.id));
  await page.goto("/#/settings");

  await page.getByRole("banner").getByRole("button", { name: f.button, exact: true }).click();
  const banner = page.getByRole("region", { name: f.banner.label });
  await expect(banner).toBeVisible();

  // Pointing outlines the card; the click is taken, so the heading's page doesn't react.
  const heading = page.getByRole("heading", { name: en.settings.display });
  await heading.hover();
  await expect(page.getByTestId("feedback-outline")).toBeVisible();
  await heading.click();

  const dialog = page.getByRole("dialog", { name: f.dialog.title });
  await expect(dialog).toBeVisible();
  const saved = dialog.getByRole("group", { name: f.dialog.saved });
  await expect(saved).toContainText(en.settings.display);
  await expect(saved).toContainText("/settings");
  await dialog.getByRole("textbox").fill("The theme buttons are hard to see");
  await dialog.getByRole("button", { name: f.dialog.send }).click();
  await expect(dialog.getByText(f.dialog.sent)).toBeVisible();
  await dialog.getByRole("button", { name: f.dialog.close }).click();

  // Saved on the server, as the caller's own open item.
  const mine = (await (await page.request.get("/api/feedback/mine")).json()) as {
    feedback: { note: string; status: string }[];
  };
  expect(mine.feedback).toEqual([
    expect.objectContaining({ note: "The theme buttons are hard to see", status: "open" }),
  ]);

  const section = page.getByRole("region", { name: f.mine.title });
  const item = section.getByRole("listitem").filter({ hasText: "The theme buttons" });
  await expect(item).toContainText(f.mine.status.open);
  await item.getByRole("button", { name: f.mine.delete }).click();
  await expect(section.getByText(f.mine.empty)).toBeVisible();

  // Whole page, from the keyboard, then cancelled.
  await page.getByRole("banner").getByRole("button", { name: f.button, exact: true }).click();
  await page.keyboard.press("Tab");
  await expect(page.getByTestId("feedback-outline")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(banner).toBeHidden();
});

// Reads only (nothing is saved), so it runs in every project: Hebrew and English, light and
// dark. A click on a link while picking chooses its part and doesn't navigate.
test("feedback: a click on a link picks its part without following it, and focus returns", async ({
  page,
}, info) => {
  const locale = info.project.name.startsWith("he") ? "he" : "en";
  const f = (locale === "he" ? he : en).feedback;
  await ownUser(page, locale);
  await page.addInitScript((l) => {
    localStorage.setItem("tik-language", l);
  }, locale);
  await page.goto("/#/");
  const button = page.getByRole("banner").getByRole("button", { name: f.button, exact: true });
  await button.focus();
  await button.press("Enter");
  await expect(page.getByRole("region", { name: f.banner.label })).toBeVisible();

  const link = page.getByRole("banner").locator('nav a[href="#/data"]');
  await link.hover();
  await expect(page.getByTestId("feedback-outline")).toBeVisible();
  await link.click();
  await expect(page).toHaveURL(/#\/$/);

  const dialog = page.getByRole("dialog", { name: f.dialog.title });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("group", { name: f.dialog.saved })).toContainText("navigation");
  await dialog.getByRole("button", { name: f.dialog.cancel }).click();
  await expect(dialog).toBeHidden();
  await expect(button).toBeFocused();
});

// The header goes from one row to two when a late answer widens it (the portfolio's name, the
// badge on Data). That must not replace the button focus returns to (#23).
for (const during of ["picking", "the dialog"] as const) {
  test(`feedback: focus returns after the header changed its rows during ${during}`, async ({
    page,
  }, info) => {
    const locale = info.project.name.startsWith("he") ? "he" : "en";
    const f = (locale === "he" ? he : en).feedback;
    await ownUser(page, locale);
    await page.addInitScript((l) => {
      localStorage.setItem("tik-language", l);
    }, locale);
    let answer = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    await page.route("**/api/portfolios", async (route) => {
      await answered;
      await route.fulfill({
        json: [{ id: 1, name: "The family's long-term portfolio", locale, role: "manage" }],
      });
    });
    // Wide enough for one row without the portfolio's name, not with it (English words are longer).
    await page.setViewportSize({ width: locale === "he" ? 1100 : 1200, height: 800 });
    await page.goto("/#/");
    const header = page.getByRole("banner");
    const layout = header.locator("[data-layout]");
    const button = header.getByRole("button", { name: f.button, exact: true });
    await button.press("Enter");
    await expect(page.getByRole("region", { name: f.banner.label })).toBeVisible();
    await expect(layout).toHaveAttribute("data-layout", "one-row");
    const widen = async () => {
      answer();
      await expect(layout).toHaveAttribute("data-layout", "two-rows");
    };

    if (during === "picking") await widen();
    await header.locator('nav a[href="#/data"]').click();
    const dialog = page.getByRole("dialog", { name: f.dialog.title });
    await expect(dialog).toBeVisible();
    if (during === "the dialog") await widen();
    await dialog.getByRole("button", { name: f.dialog.cancel }).click();
    await expect(dialog).toBeHidden();
    await expect(button).toBeFocused();
  });
}

// Back from two rows to one, the buttons themselves move in the document: the focus, and a menu
// that is open, stay with them (#23).
test("the header's controls keep focus and an open menu when its rows change both ways", async ({
  page,
}, info) => {
  const locale = info.project.name.startsWith("he") ? "he" : "en";
  const words = locale === "he" ? he : en;
  const f = words.feedback;
  // A short name and no badge, so each width is well clear of where the rows change.
  const name = "IRA";
  await ownUser(page, locale);
  await page.addInitScript((l) => {
    localStorage.setItem("tik-language", l);
  }, locale);
  await page.route("**/api/portfolios", (route) =>
    route.fulfill({ json: [{ id: 1, name, locale, role: "manage" }] }),
  );
  await page.route("**/api/health/open-counts", (route) =>
    route.fulfill({ json: { questions: 0, held_files: 0, stale: 0 } }),
  );
  const header = page.getByRole("banner");
  const layout = header.locator("[data-layout]");
  const rows = async (count: "one-row" | "two-rows") => {
    await page.setViewportSize({ width: count === "one-row" ? 1280 : 900, height: 800 });
    await expect(layout).toHaveAttribute("data-layout", count);
  };
  await page.goto("/#/");
  const switcher = header.getByRole("button", { name: new RegExp(name) });
  await expect(switcher).toBeVisible();
  const button = header.getByRole("button", { name: f.button, exact: true });

  await rows("one-row");
  await button.focus();
  await rows("two-rows");
  await expect(button).toBeFocused();
  await rows("one-row");
  await expect(button).toBeFocused();

  // The same while the dialog is open.
  await rows("two-rows");
  await button.press("Enter");
  await page.getByRole("button", { name: f.banner.whole }).click();
  const dialog = page.getByRole("dialog", { name: f.dialog.title });
  await expect(dialog).toBeVisible();
  await rows("one-row");
  await dialog.getByRole("button", { name: f.dialog.cancel }).click();
  await expect(dialog).toBeHidden();
  await expect(button).toBeFocused();

  await rows("two-rows");
  await switcher.click();
  const entry = page.getByRole("menuitem", { name: words.header.newPortfolio });
  await expect(entry).toBeVisible();
  await rows("one-row");
  await expect(entry).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(entry).toBeHidden();
  await expect(switcher).toBeFocused();
});
