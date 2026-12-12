import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// The home screen banner shows on a hosted tik in a phone's browser: the user is stubbed and the
// browser says it is an iPhone; the portfolio is real. In each language and theme.
test.use({
  baseURL: origin(PORTS.seeded),
  viewport: { width: 390, height: 844 },
  userAgent:
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1",
});

test("the home screen banner, its steps and Settings, on a phone", async ({ page }, info) => {
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const w = (language === "en" ? en : he).install;
  const me = { id: 2, email: "noa@example.com", name: "Noa", locale: language };
  await page.route("**/api/me", (route) =>
    route.fulfill({ json: { ...me, is_local: false, is_admin: false } }),
  );
  await page.route("**/api/me/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/me/keys", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/members", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/invitations", (route) => route.fulfill({ json: [] }));
  await page.addInitScript((lang) => {
    localStorage.setItem("tik-language", lang);
  }, language);
  await page.goto("/");

  const banner = page.locator('[data-fb="install-banner"]');
  await expect(banner).toBeVisible();
  const box = async (selector: string) => {
    const found = await page.locator(selector).first().boundingBox();
    if (!found) throw new Error(`${selector} isn't drawn`);
    return found;
  };
  await page.screenshot({ path: info.outputPath("banner.png") });
  // One line, below the header and above the page's content.
  const closed = await box('[data-fb="install-banner"]');
  expect(closed.height).toBeLessThan(60);
  const header = await box('[data-fb="header"]');
  expect(closed.y).toBeGreaterThanOrEqual(header.y + header.height);

  await banner.getByRole("button", { name: w.how }).click();
  await expect(banner.getByText(w.iphone.add)).toBeVisible();
  const opened = await box('[data-fb="install-banner"]');
  const content = await box('[data-fb="install-banner"] + *');
  expect(content.y).toBeGreaterThanOrEqual(opened.y + opened.height);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.screenshot({ path: info.outputPath("steps.png") });

  await banner.getByRole("button", { name: w.notNow }).click();
  await expect(banner).toBeHidden();
  await page.goto("/#/settings");
  await page.reload();
  const settings = page.getByRole("region", { name: w.title });
  await expect(settings.getByText(w.iphone.add)).toBeVisible();
  await expect(banner).toBeHidden();
  await page.screenshot({ path: info.outputPath("settings.png") });
});
