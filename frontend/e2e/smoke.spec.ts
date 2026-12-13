import { expect, test } from "./base";
import { ownUser } from "./user";

test.beforeEach(async ({ page }) => {
  await ownUser(page);
});

test("app loads in Hebrew, follows the OS theme and reaches the API", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveTitle("tik");
  await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
  const scheme = test.info().project.use.colorScheme ?? "light";
  await expect(page.locator("html")).toHaveAttribute("data-mantine-color-scheme", scheme);
  await expect(page.getByRole("navigation", { name: "ניווט ראשי" })).toBeVisible();
  // A fresh data directory: the API answers with no portfolios.
  await expect(page.getByText("עוד אין תיק. הוסיפו את הדוחות הראשונים בדף הנתונים.")).toBeVisible();
});

test("the API knows the local user", async ({ request }) => {
  const me = (await (await request.get("/api/me")).json()) as { is_local: boolean };
  expect(me.is_local).toBe(true);
});

test("language and theme switch and survive a reload", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "EN, Switch to English" }).click();
  await expect(page.locator("html")).toHaveAttribute("dir", "ltr");
  await expect(page.getByRole("link", { name: "Home", exact: true })).toBeVisible();

  const html = page.locator("html");
  const before = await html.getAttribute("data-mantine-color-scheme");
  const toggle = before === "dark" ? "Switch to light mode" : "Switch to dark mode";
  await page.getByRole("button", { name: toggle }).click();
  const after = before === "dark" ? "light" : "dark";
  await expect(html).toHaveAttribute("data-mantine-color-scheme", after);

  await page.reload();
  await expect(html).toHaveAttribute("dir", "ltr");
  await expect(html).toHaveAttribute("data-mantine-color-scheme", after);
  await expect(page.getByRole("link", { name: "Home", exact: true })).toBeVisible();
});

test("navigation reaches every page by its link", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: "תשואות" }).click();
  await expect(page).toHaveURL(/#\/returns$/);
  await expect(page.getByRole("heading", { name: "תשואות" })).toBeVisible();
  await page.getByRole("link", { name: "הגדרות" }).click();
  await expect(page.getByRole("heading", { name: "הגדרות" })).toBeVisible();
});

test.describe("the desktop header with two portfolios and many questions", () => {
  test.beforeEach(async ({ page }) => {
    // A long portfolio name and a two-digit badge: the widest header there is.
    await page.route("**/api/portfolios", (route) =>
      route.fulfill({
        json: [
          { id: 1, name: "The family's long-term portfolio", locale: "he" },
          { id: 2, name: "Second portfolio", locale: "he" },
        ],
      }),
    );
    await page.route("**/api/health/quiet", (route) =>
      route.fulfill({ json: Array.from({ length: 12 }, () => ({})) }),
    );
    await page.route("**/api/health/transfers", (route) =>
      route.fulfill({ json: { pairs: [], arrivals: [], unmatched: [], answered: [] } }),
    );
    // The badge's counts come from the server in one request.
    await page.route("**/api/health/open-counts", (route) =>
      route.fulfill({ json: { questions: 12, held_files: 0, stale: 0 } }),
    );
    await page.route("**/api/health/accounts", (route) => route.fulfill({ json: [] }));
    await page.route("**/api/health/tracks", (route) => route.fulfill({ json: [] }));
    await page.route("**/api/health/closed", (route) => route.fulfill({ json: [] }));
    await page.route("**/api/health/splits", (route) =>
      route.fulfill({ json: { questions: [], answered: [] } }),
    );
    await page.route("**/api/imports?*", (route) => route.fulfill({ json: [] }));
    await page.route("**/api/securities", (route) => route.fulfill({ json: [] }));
  });

  for (const language of ["he", "en"]) {
    for (const width of [1280, 1200, 1100, 1024, 900, 800, 721]) {
      test(`every link is whole and inside the header (${language}, ${String(width)}px)`, async ({
        page,
      }) => {
        await ownUser(page, language as "he" | "en");
        await page.setViewportSize({ width, height: 800 });
        await page.goto("/");
        const header = page.locator("header").first();
        const nav = header.getByRole("navigation");
        const links = nav.getByRole("link");
        await expect(links).toHaveCount(6);
        // The layout may switch once after the first paint (fonts, badge): let it settle,
        // so no part is read before it has moved to its place.
        const layout = header.locator("[data-layout]");
        await expect(layout).toHaveAttribute("data-layout", /^(one|two)-rows?$/);
        let previous = "";
        await expect(async () => {
          const now = (await layout.getAttribute("data-layout")) ?? "";
          const settled = now === previous;
          previous = now;
          expect(settled).toBe(true);
        }).toPass();
        await expect(nav.getByText("12", { exact: true })).toBeVisible();
        const box = await header.boundingBox();
        if (!box) throw new Error("no header");
        for (const element of [
          ...(await links.all()),
          ...(await header.getByRole("button").all()),
          ...(await header.getByRole("link").all()),
        ]) {
          await expect(element).toBeInViewport({ ratio: 1 });
          const b = await element.boundingBox();
          if (!b) throw new Error("no box");
          expect(b.y).toBeGreaterThanOrEqual(box.y - 1);
          expect(b.y + b.height).toBeLessThanOrEqual(box.y + box.height + 1);
          expect(b.x).toBeGreaterThanOrEqual(box.x - 1);
          expect(b.x + b.width).toBeLessThanOrEqual(box.x + box.width + 1);
        }
        // The page starts below the header, not under it.
        const heading = await page.getByRole("heading", { level: 1 }).boundingBox();
        expect(heading && heading.y >= box.y + box.height).toBe(true);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
          width,
        );
      });
    }
  }
});

test.describe("on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("bottom tabs, and a More sheet that closes with Escape", async ({ page }) => {
    await page.goto("/");
    const tabs = page.getByRole("navigation", { name: "ניווט ראשי" });
    await expect(tabs.getByRole("link", { name: "תשואות" })).toBeVisible();
    await tabs.getByRole("button", { name: /עוד/ }).click();
    const sheet = page.getByRole("dialog", { name: "עוד" });
    await expect(sheet.getByRole("link", { name: "עלויות" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      390,
    );
  });
});
