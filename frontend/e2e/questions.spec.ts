import { origin, PORTS } from "../ports";
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// The admin's question about a shared security through the real backend (e2e/seed.py asks it).
// Answers change the shared seeded server, so one project runs this, and it ends as it began.
test("a shared security's question: keep, change the answer, use it, undo", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "he-light", "edits shared data once per run");
  const s = he.data.sharedSecurity;
  const change = he.data.questions.changeAnswer;

  await page.goto(`${origin(PORTS.seeded)}/#/data`);
  const card = page.getByRole("article", { name: s.kind });
  await expect(card).toContainText("ZZFUND");
  await card.getByRole("button", { name: s.keepUnknown }).click();
  await expect(card.getByRole("status")).toBeVisible();
  await card.getByRole("button", { name: change }).click();

  await card.getByRole("button", { name: /ZZFUND/ }).click();
  await expect(card.getByRole("status")).toContainText("ZZFUND");
  // After a reload the answer is under the earlier ones, where it can be changed back.
  await page.reload();
  await expect(card).toBeHidden();
  await page.getByRole("button", { name: /\(1\)$/ }).click();
  await page
    .getByRole("list", { name: he.data.answered.title })
    .getByRole("listitem")
    .filter({ hasText: "ZZFUND" })
    .getByRole("button")
    .click();
  await expect(card.getByRole("button", { name: s.keepUnknown })).toBeVisible();
});
