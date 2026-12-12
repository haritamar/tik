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
