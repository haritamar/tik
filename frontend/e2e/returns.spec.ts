import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import { expect, test } from "./base";
import { ownUser } from "./user";

// The synthetic portfolio of e2e/seed.py (invented values).
test("Returns' period keeps its choice in the URL and labels the whole-period column", async ({
  page,
}) => {
  await page.goto(`${origin(PORTS.seeded)}/#/returns`);
  const table = page.getByRole("region", { name: "לפי חשבון ושנה" });
  await expect(table.getByRole("columnheader", { name: "כל התקופה" })).toBeVisible();
  const period = page.getByRole("group", { name: "תקופה" });
  await period.getByRole("button", { name: "שנה", exact: true }).click();
  await expect(page).toHaveURL(/period=1y/);
  await expect(period.getByRole("button", { name: "שנה", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect(
    table.getByRole("columnheader", { name: /^מאז \d{2}\/\d{2}\/\d{4}$/ }),
  ).toBeVisible();
  await period.getByRole("button", { name: "הכול" }).click();
  await expect(table.getByRole("columnheader", { name: "כל התקופה" })).toBeVisible();
});

interface YearRow {
  /** The costs have it; the returns' year is their start's. */
  year?: number;
  partial?: boolean;
  start: string;
  end: string;
}

/** A first year from June, whole years, and the report's own last year. */
function stretched<T extends YearRow>(rows: T[], count: number): T[] {
  const last = rows.reduce((a, b) => (b.end > a.end ? b : a));
  const end = Number(last.end.slice(0, 4));
  return Array.from({ length: count }, (_, i) => {
    const year = end - count + 1 + i;
    const first = i === 0;
    return {
      ...last,
      ...(last.year === undefined ? {} : { year }),
      start: `${String(year)}-${first ? "06-01" : "01-01"}`,
      ...(year === end ? {} : { end: `${String(year)}-12-31`, partial: first }),
    };
  });
}

/**
 * The demo portfolio, with as many years in its yearly returns and costs as the returned function
 * was last given. Each answer is asked for once: the demo's take a while to compute.
 */
async function withYears(page: Page): Promise<(years: number) => void> {
  let count = 0;
  type Body = { rows: (YearRow & { account_id: number | null })[]; totals?: YearRow[] };
  const answers = new Map<string, Body>();
  await page.route(/\/api\/analytics\/(returns\?.*by=year|costs)/, async (route) => {
    const url = route.request().url();
    const body = answers.get(url) ?? ((await (await route.fetch()).json()) as Body);
    answers.set(url, body);
    await route.fulfill({
      json: body.totals
        ? { ...body, totals: stretched(body.totals, count) }
        : {
            ...body,
            rows: stretched(
              body.rows.filter((r) => r.account_id === null),
              count,
            ),
          },
    });
  });
  return (years) => {
    count = years;
  };
}

/** Pairs of axis texts (labels and notes) whose boxes overlap. */
async function overlaps(page: Page, chart: string): Promise<string[]> {
  return page.locator(`${chart} [data-axis]`).evaluateAll((spans) => {
    const boxes = spans.map((s) => ({ text: s.textContent, box: s.getBoundingClientRect() }));
    return boxes.flatMap((a, i) =>
      boxes
        .slice(i + 1)
        .filter(
          (b) =>
            a.box.left < b.box.right &&
            b.box.left < a.box.right &&
            a.box.top < b.box.bottom &&
            b.box.top < a.box.bottom,
        )
        .map((b) => `${a.text} / ${b.text}`),
    );
  });
}

/** The values above or below the bars that run into a bar or into another value. */
async function collisions(page: Page, chart: string): Promise<string[]> {
  return page.locator(`${chart} [data-value]`).evaluateAll((spans, within) => {
    const values = spans.map((s) => {
      const box = s.getBoundingClientRect();
      // The digits take about 10px in the middle of their line.
      const middle = box.top + box.height / 2;
      return {
        text: s.textContent,
        left: box.left,
        right: box.right,
        top: middle - 5,
        bottom: middle + 5,
      };
    });
    const bars = [...document.querySelectorAll(`${within} [data-bar]`)].map((b) => {
      const { left, right, top, bottom } = b.getBoundingClientRect();
      return { text: "a bar", left, right, top, bottom };
    });
    return values.flatMap((a, i) =>
      [...values.slice(i + 1), ...bars]
        .filter((b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom)
        .map((b) => `${a.text} / ${b.text}`),
    );
  }, chart);
}

const CHARTS = [
  { path: "returns", chart: "[data-fb='annual-returns-chart']" },
  { path: "costs", chart: "[data-fb='costs-chart']" },
];

for (const { path, chart } of CHARTS)
  test.describe(`The ${path} by year on a wide screen`, () => {
    test.describe.configure({ timeout: 120_000 });
    test.use({ viewport: { width: 1200, height: 900 } });

    test("few years show every value, and with many none runs into a bar", async ({ page }) => {
      await ownUser(page, test.info().project.use.locale === "en-US" ? "en" : "he");
      await page.addInitScript(() => {
        window.localStorage.setItem("tik-portfolio", "demo");
      });
      const setYears = await withYears(page);
      const bars = page.locator(`${chart} button:has([data-bar])`);
      const values = page.locator(`${chart} [data-value]`);
      for (const years of [3, 10, 17]) {
        setYears(years);
        await page.goto(`${origin(PORTS.demo)}/#/${path}`);
        await page.reload();
        await expect(bars).toHaveCount(years, { timeout: 60_000 });
        await page.evaluate(() => document.fonts.ready);
        await expect.poll(() => collisions(page, chart)).toEqual([]);
        if (years === 3) await expect(values).toHaveCount(path === "returns" ? 6 : 3);
      }
    });
  });

for (const { path, chart } of CHARTS)
  test.describe(`The ${path} by year on a phone`, () => {
    // Every project reads the demo at once, as in demo.spec.ts.
    test.describe.configure({ timeout: 120_000 });
    test.use({ viewport: { width: 390, height: 844 } });

    test("few years keep whole labels, many are thinned, too many scroll", async ({ page }) => {
      await ownUser(page, test.info().project.use.locale === "en-US" ? "en" : "he");
      await page.addInitScript(() => {
        window.localStorage.setItem("tik-portfolio", "demo");
      });
      const setYears = await withYears(page);
      const bars = page.locator(`${chart} button:has([data-bar])`);
      const labels = page.locator(`${chart} [data-axis=label]`);
      const notes = page.locator(`${chart} [data-axis=note]`);
      const open = async (years: number) => {
        setYears(years);
        await page.goto(`${origin(PORTS.demo)}/#/${path}`);
        await page.reload();
        await expect(bars).toHaveCount(years, { timeout: 60_000 });
        await bars.last().scrollIntoViewIfNeeded();
        await page.evaluate(() => document.fonts.ready);
        // Checked again until the app's font has replaced the system's.
        await expect.poll(() => overlaps(page, chart)).toEqual([]);
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
      };

      await open(3);
      await expect(labels).toHaveCount(3);
      await expect(labels.first()).toContainText("01/06");
      await expect(notes).toHaveCount(path === "returns" ? 3 : 0);

      await open(17);
      await expect(labels.first()).toHaveText(/^(20|')\d{2}$/);
      await expect(labels.last()).toHaveText(/^(20|')\d{2}$/);
      expect(await labels.count()).toBeGreaterThan(4);
      await expect(notes).toHaveCount(0);
      await expect(bars.first()).toBeInViewport({ ratio: 0.9 });
      await expect(bars.last()).toBeInViewport({ ratio: 0.9 });
      // What the axis leaves out of the partial first year is in the tooltip.
      await bars.first().click();
      await expect(page.locator(`${chart} [role=status]`)).toContainText("01/06");

      await open(40);
      await expect(bars.last()).toBeInViewport({ ratio: 0.9 });
      await expect(bars.first()).not.toBeInViewport();
    });
  });

test.describe("The by-year chart's range on a desktop", () => {
  test.describe.configure({ timeout: 120_000 });

  test("dragging across the bars zooms to their years, and a preset survives a reload", async ({
    page,
  }) => {
    const english = test.info().project.use.locale === "en-US";
    await ownUser(page, english ? "en" : "he");
    await page.addInitScript(() => {
      window.localStorage.setItem("tik-portfolio", "demo");
    });
    (await withYears(page))(40);
    const card = page.locator("[data-fb='annual-returns-chart']");
    const bars = card.locator("button:has([data-bar])");
    const reset = card.getByRole("button", { name: english ? "Reset zoom" : "איפוס הגדלה" });
    await page.goto(`${origin(PORTS.demo)}/#/returns`);
    await expect(bars).toHaveCount(40, { timeout: 60_000 });

    const drag = async (from: number, to: number) => {
      await bars.nth(to).scrollIntoViewIfNeeded();
      const a = await bars.nth(from).boundingBox();
      const b = await bars.nth(to).boundingBox();
      if (!a || !b) throw new Error("a bar has no box");
      const y = a.y + a.height / 2;
      await page.mouse.move(a.x + a.width / 2, y);
      await page.mouse.down();
      await page.mouse.move(b.x + b.width / 2, y, { steps: 8 });
    };
    await drag(30, 35);
    await expect(card.getByTestId("zoom-shade")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(card.getByTestId("zoom-shade")).toBeHidden();
    await page.mouse.up();
    await expect(bars).toHaveCount(40);

    await drag(30, 35);
    await page.mouse.up();
    await expect(bars).toHaveCount(6);
    await expect(page).toHaveURL(/yearsFrom=\d{4}&yearsTo=\d{4}/);
    await expect(reset).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(bars).toHaveCount(40);
    await expect(reset).toBeHidden();

    await card.getByRole("button", { name: english ? "5Y" : "5 שנים" }).click();
    await expect(bars).toHaveCount(5);
    await expect(card.locator("[data-axis=label]")).toHaveCount(5);
    await page.reload();
    await expect(bars).toHaveCount(5, { timeout: 60_000 });
    await expect(page).toHaveURL(/years=5y/);
  });
});
