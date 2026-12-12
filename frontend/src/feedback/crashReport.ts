// Reports a screen that failed to render: the error's type, the names of the error boundaries it
// passed (outside in) and the route's pattern. Never a message, a stack, React's component
// stack, props, state or text: those can carry what the screen showed. See docs/plan/19-feedback-and-error-log.md, old#138.

import { api } from "../api/client";
import { PAGES } from "../shell/nav";

const IDENTIFIER = /^[A-Za-z_$][A-Za-z0-9_$]{0,59}$/;

/** What was sent already, by (type, path, route): each crash is reported once per page load. */
const sent = new Set<string>();

/** For tests: forget what was sent. */
export function resetCrashReports(): void {
  sent.clear();
}

/** The error's name when it has the shape of an identifier, else its class's, else "Error". */
export function errorType(error: unknown): string {
  if (error instanceof Error) {
    for (const name of [error.name, error.constructor.name]) {
      if (IDENTIFIER.test(name)) return name;
    }
  }
  return "Error";
}

/** The router's pattern for a location, never the location itself (it may carry an id). */
export function routePattern(path: string): string {
  return PAGES.find((p) => p.path === path)?.path ?? "/not-found";
}

/** The page's boundary name: `page:returns`. */
export function pageName(path: string): string {
  return `page:${PAGES.find((p) => p.path === path)?.id ?? "not-found"}`;
}

/** Fire and forget: a failure, offline or not, is swallowed with no retry. */
export function reportCrash(error: unknown, boundaries: readonly string[], route: string): void {
  const body = { type: errorType(error), path: boundaries.join(" > "), route };
  const key = JSON.stringify(body);
  if (sent.has(key)) return;
  sent.add(key);
  try {
    api.POST("/api/errors/client", { body }).then(
      () => undefined,
      () => undefined,
    );
  } catch {
    // reporting never fails the page
  }
}
