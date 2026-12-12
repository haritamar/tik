import type { Page } from "@playwright/test";

/**
 * The user's language lives on the server (GET/PATCH /api/me), shared by every test of a
 * run, so each test gets its own user in that language: a change can't leak into a parallel
 * test.
 */
export async function ownUser(page: Page, locale: "he" | "en" = "he") {
  let me = { id: 1, email: "local@tik.invalid", name: "local", locale, is_local: true };
  await page.route("**/api/me", async (route) => {
    if (route.request().method() === "PATCH") {
      me = { ...me, ...(route.request().postDataJSON() as { locale: "he" | "en" }) };
    }
    await route.fulfill({ json: me });
  });
}
