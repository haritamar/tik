import { origin, PORTS } from "../ports";
import { expect, test } from "./base";

// A synthetic portfolio (e2e/seed.py): an Otsar account and a Phoenix pension valued to its
// latest report, so the † shows. Invented values.
const HOME = `${origin(PORTS.seeded)}/`;

test("Home shows the portfolio, its returns, the chart and the breakdown", async ({ page }) => {
  await page.goto(HOME);
  const worth = page.getByRole("region", { name: "שווי נקי" });
  await expect(worth).toContainText("₪");
  await expect(worth).toContainText("השינוי מאז 1 בינואר");
  // What the † means: one line above the cards.
  await expect(page.getByRole("note")).toContainText("מוקדם יותר");
  const returns = page.getByRole("region", { name: "תשואה על הכסף שלך (XIRR)" });
  await expect(returns).toContainText("בשנה, מאז 01/01/2024");
  await expect(returns).toContainText("†");

  // The chart's tooltip, by keyboard.
  const chart = page.getByRole("slider", { name: "שווי התיק מול ההפקדות נטו לאורך זמן" });
  await chart.focus();
  await page.keyboard.press("Home");
  await expect(page.getByRole("status")).toContainText("הפקדות נטו");
  await page.getByRole("button", { name: "שנה", exact: true }).click();
  await expect(page.getByRole("button", { name: "שנה", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );

  const breakdown = page.getByRole("region", { name: "פירוט" });
  await expect(breakdown.getByText("Otsar Ha-Hayal")).toBeVisible();
  await breakdown.getByRole("button", { name: "פתיחת חיסכון פנסיוני" }).click();
  // The account names its row, and its notes under the table (an estimated stretch) name it too.
  await expect(breakdown.getByText("הפניקס פנסיה מקיפה").first()).toBeVisible();
  await expect(page.getByRole("region", { name: "לפי סוג נכס" }).getByRole("img")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
    page.viewportSize()?.width ?? 0,
  );
});

test("Home's chart zooms by dragging, keeps the range in the URL and resets", async ({ page }) => {
  await page.goto(HOME);
  const chart = page.getByRole("slider", { name: "שווי התיק מול ההפקדות נטו לאורך זמן" });
  await expect(chart).toBeVisible();
  // The mouse only reaches what is on screen: the chart can sit below the cards.
  await chart.scrollIntoViewIfNeeded();
  const box = await chart.boundingBox();
  if (!box) throw new Error("the chart has no box");
  const y = box.y + box.height / 2;
  await page.mouse.move(box.x + box.width * 0.3, y);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * 0.6, y, { steps: 5 });
  await page.mouse.move(box.x + box.width * 0.8, y, { steps: 5 });
  await page.mouse.up();
  await expect(page).toHaveURL(/range=all&from=\d{4}-\d{2}-\d{2}&to=\d{4}-\d{2}-\d{2}/);
  await expect(page.getByRole("button", { name: "מותאם" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByLabel("מתאריך")).toBeVisible();
  await page.reload();
  await expect(page.getByRole("button", { name: "איפוס הגדלה" })).toBeVisible();
  await page.getByRole("button", { name: "איפוס הגדלה" }).focus();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "איפוס הגדלה" })).toBeHidden();
  await expect(page).toHaveURL(/\?range=all#/);
});

test("Returns opens an account's securities and a security's drawer", async ({ page }) => {
  await page.goto(`${HOME}#/returns`);
  const table = page.getByRole("region", { name: "לפי חשבון ושנה" });
  await table.getByRole("button", { name: "פתיחת Otsar Ha-Hayal" }).click();
  await table.getByRole("button", { name: "תעודת סל סינתטית" }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText("תשואה לפי שנה")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
});

test("Home's breakdown rows open Returns scoped to them, and a security's details", async ({
  page,
}) => {
  await page.goto(HOME);
  const breakdown = page.getByRole("region", { name: "פירוט" });
  await breakdown.getByRole("link", { name: "התשואות של Otsar Ha-Hayal" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "תשואות" })).toBeVisible();
  await expect(page).toHaveURL(/\?account=\d+#\/returns$/);
  await expect(page.getByRole("combobox", { name: "חשבון" })).not.toHaveValue("");
  // Back lands on Home (the query and the hash change together), and Forward on Returns.
  await page.goBack();
  await expect(page.getByRole("region", { name: "פירוט" })).toBeVisible();
  await expect(page).toHaveURL(/\/(#\/)?$/);
  await page.goForward();
  await expect(page.getByRole("combobox", { name: "חשבון" })).not.toHaveValue("");
  await page.goBack();
  await breakdown.getByRole("button", { name: "פתיחת Otsar Ha-Hayal" }).click();
  await breakdown.getByRole("link", { name: "התשואות של תעודת סל סינתטית" }).click();
  await expect(page.getByRole("dialog").getByText("תשואה לפי שנה")).toBeVisible();
});

test("Back and Forward follow a move by the menu, with Home's range", async ({ page }) => {
  await page.goto(`${HOME}?range=1y#/`);
  await expect(page.getByRole("button", { name: "שנה", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page
    .getByRole("navigation", { name: "ניווט ראשי" })
    .getByRole("link", { name: "תשואות" })
    .click();
  await expect(page.getByRole("heading", { level: 1, name: "תשואות" })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("heading", { level: 1, name: "סקירה" })).toBeVisible();
  await expect(page).toHaveURL(/\?range=1y#\/$/);
  await expect(page.getByRole("button", { name: "שנה", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.goForward();
  await expect(page.getByRole("heading", { level: 1, name: "תשואות" })).toBeVisible();
});

test.describe("on a phone", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("Home's breakdown is a list of cards and nothing scrolls sideways", async ({ page }) => {
    await page.goto(HOME);
    const breakdown = page.getByRole("region", { name: "פירוט" });
    await expect(breakdown.getByText("Otsar Ha-Hayal")).toBeVisible();
    await expect(breakdown.getByRole("table")).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      390,
    );
  });
});

test("Allocation shows exposure and net worth, and splits by account", async ({ page }) => {
  await page.goto(`${HOME}#/allocation`);
  await expect(page.getByRole("region", { name: "חשיפה ושווי נקי" })).toContainText("שווי נקי");
  await page.getByRole("button", { name: "חשבון", exact: true }).click();
  await expect(
    page.getByRole("region", { name: "חשיפה לפי חשבון" }).getByRole("listitem").first(),
  ).toBeVisible();
  await expect(
    page.getByRole("region", { name: "אחזקות" }).getByText("לא מסווג").first(),
  ).toBeVisible();
});

test("Costs shows the years stacked by type and a table for a chosen year", async ({ page }) => {
  await page.goto(`${HOME}#/costs`);
  const chart = page.getByRole("region", { name: "עלויות לפי שנה" });
  await chart.getByRole("button").first().focus();
  await expect(chart.getByRole("status")).toContainText("סה״כ");
  const table = page.getByRole("region", { name: "לפי חשבון" });
  // The estimated fund fees are a column before the total, and each headline says its part.
  const columns = await table.getByRole("columnheader").allTextContents();
  const fees = columns.indexOf("דמי ניהול בקרנות (הערכה)");
  expect(fees).toBeGreaterThan(0);
  expect(columns[fees + 1]).toBe("סה״כ");
  await expect(
    page
      .locator('[data-fb="kpis"]')
      .getByText(/דמי ניהול בקרנות \(הערכה\)/)
      .first(),
  ).toBeVisible();
  await table.getByRole("button", { name: "2024" }).click();
  await expect(table.getByText("הפניקס פנסיה מקיפה")).toBeVisible();
  await page.getByRole("button", { name: "% מהנכסים" }).click();
  await expect(page.getByText("כאחוז מהשווי הממוצע באותה שנה")).toBeVisible();
});
