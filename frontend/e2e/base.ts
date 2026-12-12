import { expect, test as base } from "@playwright/test";

/**
 * The `test` every spec uses (old#635): the browser's own report of a Content-Security-Policy
 * violation (a blocked script, style, image, font, connection or worker) fails the test, so a
 * page or library that needs a source the policy lacks shows up here, not in a user's console.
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
    await provide(page);
    if (!allowCspViolations) expect(violations, "CSP violations in the console").toEqual([]);
  },
});

export { expect };
