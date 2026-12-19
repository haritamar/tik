import { expect, test as base } from "@playwright/test";

/** One grey pixel. */
const TILE = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNoAAAAggCBd81ytgAAAABJRU5ErkJggg==",
  "base64",
);

/**
 * The `test` every spec uses (old#635): the browser's own report of a Content-Security-Policy
 * violation (a blocked script, style, image, font, connection or worker) fails the test, so a
 * page or library that needs a source the policy lacks shows up here, not in a user's console.
 * The map's tiles are answered here: no test asks OpenStreetMap for one.
 * A spec that expects one (the framing check) sets `allowCspViolations`.
 */
export const test = base.extend<{ allowCspViolations: boolean }>({
  allowCspViolations: [false, { option: true }],
  page: async ({ page, allowCspViolations }, provide) => {
    const violations: string[] = [];
    page.on("console", (message) => {
      const text = message.text();
      if (/Content Security Policy|Content-Security-Policy|Refused to/i.test(text)) {
        violations.push(text);
      }
    });
    await page.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (e) => {
        console.error(`Content Security Policy violation: ${e.violatedDirective} ${e.blockedURI}`);
      });
    });
    await page.route("https://tile.openstreetmap.org/**", (route) =>
      route.fulfill({ contentType: "image/png", body: TILE }),
    );
    await provide(page);
    if (!allowCspViolations) expect(violations, "CSP violations in the console").toEqual([]);
  },
});

export { expect };
