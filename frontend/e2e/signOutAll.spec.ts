import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// Sign out on all devices shows on a hosted tik only, and this one is local: the user and the
// sign-out are stubbed (the backend's own tests cover them). On a phone, in each language.
test.use({ baseURL: origin(PORTS.import), viewport: { width: 390, height: 844 } });

test("signing out on all devices asks first, then shows the sign-in page", async ({
  page,
}, info) => {
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const s = language === "en" ? en : he;
  const o = s.settings.signOutAll;
  let ended = 0;
  await page.route("**/api/me", (route) =>
    ended > 0
      ? route.fulfill({ status: 401, json: { code: "signed_out", message: "", details: {} } })
      : route.fulfill({
          json: {
            id: 2,
            email: "noa@example.com",
            name: "Noa",
            locale: language,
            is_local: false,
            is_admin: false,
          },
        }),
  );
  await page.route("**/api/me/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/me/keys", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/members", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/auth/logout-all", (route) => {
    ended += 1;
    return route.fulfill({ status: 204 });
  });
  await page.addInitScript((lang) => {
    localStorage.setItem("tik-language", lang);
  }, language);

  await page.goto("/#/settings");
  const card = page.getByRole("region", { name: o.title, exact: true });
  await card.getByRole("button", { name: o.action }).click();
  await expect(card.getByText(o.confirm)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  expect(ended).toBe(0);
  await card.getByRole("button", { name: o.confirmYes }).click();
  await expect(page.getByRole("link", { name: s.signin.button })).toBeVisible();
  expect(ended).toBe(1);
});
