import { origin, PORTS } from "../ports";
import { expect, test } from "./base";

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
