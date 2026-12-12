import type { TestInfo } from "@playwright/test";

/**
 * A portfolio name of this test's own, per project and per attempt: names are unique on a
 * server, and a retry runs against the same one, where the failed attempt's portfolio still is.
 */
export function portfolioName(label: string, info: TestInfo) {
  const attempt = info.retry > 0 ? ` retry ${String(info.retry)}` : "";
  return `e2e ${label} ${info.project.name}${attempt}`;
}
