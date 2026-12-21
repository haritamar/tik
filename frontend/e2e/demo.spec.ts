import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { type PageId, PAGES } from "../src/shell/nav";
import { expect, test } from "./base";
import { ownUser } from "./user";

// Every page has something to show in the demo portfolio (#48), on a server that has the demo and
// no portfolio of the user's own. Nothing here writes, so every test shares it.
const BASE = origin(PORTS.demo);

/**
 * What each page shows in the demo: a `data-fb` name, then what must be inside it where the card
 * stays without its data (a chart, a row). A new page must say it here, and the demo must have the
 * data for it (backend/src/tik/demo/).
 */
const SHOWS: Record<PageId, readonly string[]> = {
  home: [
    "net-worth",
    "return",
    "freshness",
    "wealth-chart g path",
    "breakdown tbody tr button",
    "class-donut li",
    "property-notes li",
  ],
  returns: [
    "kpi",
    "risk-figure",
    "annual-returns-chart [data-bar]",
    "accounts-table tbody tr",
    "tags-table tbody tr",
    "wealth-chart g path",
    "property-notes li",
  ],
  allocation: [
    "split li",
    "exposure",
    "stocks",
    "concentration li",
    "holdings-table tbody tr",
    "property-notes li",
  ],
  realEstate: [
    "kpi",
    "property-years tbody tr",
    "property-basis",
    "property-map img",
    "mortgage-years li",
  ],
  costs: ["kpi", "costs-chart [data-bar]", "costs-table tbody tr", "property-notes li"],
  transactions: ["totals", "transactions-table tbody tr", "pager"],
  data: [
    "question-card",
    "suggested-answer",
    "added-batch",
    "freshness-table tbody tr",
    "market-data",
  ],
  settings: ["account-row"],
};

/** What is empty in the demo all the same, and why. One that isn't empty any more fails too. */
const EMPTY: Partial<Record<PageId, (t: typeof en) => string>> = {
  settings: (t) => t.feedback.mine.empty, // the user's own notes, not the portfolio's
};

/** The names of the keys whose texts say that there is nothing to show, or that it failed. */
const NOTHING = /empty|nodata|noportfolio|loaderror|^load$|^crash|comingsoon|notfound/i;

/** Those texts, each without its parameters: its longest fixed part. */
function nothingTexts(strings: object, inside = false): string[] {
  return Object.entries(strings).flatMap(([key, value]: [string, unknown]) => {
    const found = inside || NOTHING.test(key);
    if (typeof value === "object" && value !== null) return nothingTexts(value, found);
    if (!found || typeof value !== "string") return [];
    return value.split(/{{.*?}}|<.*?>/).sort((a, b) => b.length - a.length)[0] ?? [];
  });
}

/** The page is complete, shows everything it should, and nothing on it is empty or failed. */
async function expectData(page: Page, shown: readonly string[], empty: readonly string[] = []) {
  for (const what of shown) {
    const selector = what.replace(/^\S+/, '[data-fb="$&"]');
    await expect(page.locator(selector).first(), what).toBeVisible(slowly);
  }
  await expect(page.locator('[aria-busy="true"]')).toHaveCount(0, slowly);
  await page.waitForLoadState("networkidle"); // a section whose answer hasn't come yet isn't empty
  await expect(page.locator('[role="alert"]:visible')).toHaveCount(0);
  const text = await page.locator("body").innerText();
  expect(nothingTexts(words()).filter((nothing) => text.includes(nothing))).toEqual(empty);
}

const language = () => (test.info().project.use.locale === "en-US" ? "en" : "he");
const words = () => (language() === "en" ? en : he);

/** What failed while the test ran: a request to the API, or the page's own code. */
let failures: string[] = [];

// The demo holds five years of eleven accounts, and every project reads it at once.
test.describe.configure({ timeout: 120_000 });
const slowly = { timeout: 60_000 };

test.beforeEach(async ({ page }) => {
  await ownUser(page, language());
  failures = [];
  page.on("pageerror", (error) => failures.push(error.message));
  page.on("response", (response) => {
    if (response.status() >= 400) failures.push(`${String(response.status())} ${response.url()}`);
  });
});

test.afterEach(() => {
  expect(failures, "failed requests and errors").toEqual([]);
});

for (const { id, path } of PAGES) {
  test(`the demo has data on ${id}`, async ({ page }) => {
    await page.addInitScript(() => {
      window.localStorage.setItem("tik-portfolio", "demo");
    });
    await page.goto(`${BASE}/#${path}`);
    await expect(page.getByRole("region", { name: words().demo.name })).toContainText(
      words().demo.banner,
      slowly,
    );
    const empty = EMPTY[id]?.(words());
    await expectData(page, SHOWS[id], empty === undefined ? [] : [empty]);
  });
}

test("a year of the demo's mortgage opens to its months, one of them worked out", async ({
  page,
}) => {
  await page.addInitScript(() => {
    window.localStorage.setItem("tik-portfolio", "demo");
  });
  await page.goto(`${BASE}/#/real-estate`);
  const years = page.locator('[data-fb="mortgage-years"]').first();
  await years.getByRole("button").nth(1).click(slowly); // last year: its statement is in
  await expect(years.getByRole("table").getByRole("row")).toHaveCount(13);
  await expect(years.getByText(words().realEstate.mortgage.workedOut)).toHaveCount(1);
});

test("the demo's rented home says what its mortgage left in cash", async ({ page }) => {
  await page.addInitScript(() => {
    window.localStorage.setItem("tik-portfolio", "demo");
  });
  await page.goto(`${BASE}/#/real-estate`);
  const flat = page.locator('[data-fb="property-card"]').nth(1);
  await expect(flat.locator('[data-fb="property-owed"]')).toBeVisible(slowly);
  await expect(flat.locator('[data-fb="property-equity"]')).toBeVisible();
  const cash = flat.locator('[data-fb="cash-on-cash"]');
  await expect(cash).toContainText("%");
});

test("someone with no portfolio opens the demo by its link, and a security in it", async ({
  page,
}) => {
  const t = words();
  await page.goto(`${BASE}/#/allocation`);
  await expect(page.getByText(t.home.noPortfolio)).toBeVisible(slowly);
  await expect(page.getByText(t.demo.banner)).toBeHidden();
  await page.getByRole("button", { name: t.demo.open }).click();
  await expect(page.getByRole("region", { name: t.demo.name })).toContainText(
    t.demo.banner,
    slowly,
  );
  await expectData(page, SHOWS.allocation);

  const [opens = ""] = t.allocation.openSecurity.split("{{name}}");
  await page
    .locator('[data-fb="holdings-table"]')
    .getByRole("button", { name: new RegExp(`^${opens}`) })
    .first()
    .click();
  await expectData(page, ["value-chart", "years-table"]);
});

test("the portfolio menu opens the demo, and Data takes no files in it", async ({ page }) => {
  const t = words();
  await page.goto(`${BASE}/#/data`);
  await page.getByRole("button", { name: t.header.choosePortfolio }).click();
  await page.getByRole("menuitem", { name: t.demo.name }).click();
  await expect(page.getByRole("region", { name: t.demo.name })).toContainText(
    t.demo.banner,
    slowly,
  );
  await expectData(page, SHOWS.data);
  await expect(page.getByText(t.demo.readOnly)).toBeVisible();
  await expect(page.locator('[data-fb="add-reports"], input[type="file"]')).toHaveCount(0);
});
