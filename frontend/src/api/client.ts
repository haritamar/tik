import createClient, { type Middleware } from "openapi-fetch";

import { markSignedOut } from "../auth/signedOut";
import type { paths } from "./schema";

export const PORTFOLIO_HEADER = "X-Tik-Portfolio";
/** Every request carries it: the server (local and hosted) refuses a change without it, and no other site can send it. */
export const CSRF_HEADER = "X-Tik-Csrf";

/** An API error the UI can show: the response's error code, or "network" when no response came. */
export class ApiFailure extends Error {
  constructor(
    readonly code: string,
    readonly status: number | null,
    options?: ErrorOptions,
    /** The error's `details` (what a question needs, e.g. the latest price on unit_mismatch). */
    readonly details: Record<string, unknown> = {},
  ) {
    super(code, options);
    this.name = "ApiFailure";
  }
}

/** The server is overloaded or timed out (Cloud Run's 429, a proxy's 503 or 504): not a wrong request. */
export function isBusy(error: unknown): boolean {
  return (
    error instanceof ApiFailure &&
    (error.status === 429 || error.status === 503 || error.status === 504)
  );
}

export const api = createClient<paths>({
  baseUrl: window.location.origin,
  // Resolve fetch per call so test stubs apply; a request that gets no response at all
  // (offline, server down) fails as "network".
  fetch: (request) =>
    globalThis.fetch(request).catch((cause: unknown) => {
      throw new ApiFailure("network", null, { cause });
    }),
});

let currentPortfolio: number | null = null;

/**
 * The portfolio a request is about when it doesn't name one: set by the portfolio switcher.
 * Portfolio-data queries pass the id from their key (`forPortfolio` in keys.ts), which wins.
 */
export function setCurrentPortfolio(portfolioId: number | null): void {
  currentPortfolio = portfolioId;
}

export function getCurrentPortfolio(): number | null {
  return currentPortfolio;
}

export const portfolioMiddleware: Middleware = {
  onRequest({ request }) {
    if (currentPortfolio !== null && !request.headers.has(PORTFOLIO_HEADER)) {
      request.headers.set(PORTFOLIO_HEADER, String(currentPortfolio));
    }
    return request;
  },
};

export const csrfMiddleware: Middleware = {
  onRequest({ request }) {
    request.headers.set(CSRF_HEADER, "1");
    return request;
  },
};

/** A 401 `signed_out` anywhere means the session ended: the app shows the sign-in page. */
export const signedOutMiddleware: Middleware = {
  async onResponse({ response }) {
    if (response.status !== 401) return undefined;
    try {
      if (errorCode(await response.clone().json()) === "signed_out") markSignedOut();
    } catch {
      // not our error shape: not a sign-out
    }
    return undefined;
  },
};

api.use(portfolioMiddleware);
api.use(csrfMiddleware);
api.use(signedOutMiddleware);

/** The error's stable `code` (the API's `{code, message, details}` shape). */
function errorCode(body: unknown): string {
  if (typeof body === "object" && body !== null && "code" in body) {
    const code = body.code;
    if (typeof code === "string") return code;
  }
  return "unknown";
}

function errorDetails(body: unknown): Record<string, unknown> {
  if (typeof body === "object" && body !== null && "details" in body) {
    const details = body.details;
    if (typeof details === "object" && details !== null) return details as Record<string, unknown>;
  }
  return {};
}

/**
 * For a response with no body (204): throws ApiFailure on an error response, else nothing. The
 * status decides: an error with an empty body (a proxy's 503) has no `error`.
 */
export function unwrapEmpty(result: { error?: unknown; response: Response }): void {
  if (result.error !== undefined || !result.response.ok) {
    throw new ApiFailure(
      errorCode(result.error),
      result.response.status,
      undefined,
      errorDetails(result.error),
    );
  }
}

/** Unwraps an openapi-fetch result, throwing ApiFailure on an error response. */
export function unwrap<T>(result: { data?: T; error?: unknown; response: Response }): T {
  if (result.error !== undefined || result.data === undefined) {
    throw new ApiFailure(
      errorCode(result.error),
      result.response.status,
      undefined,
      errorDetails(result.error),
    );
  }
  return result.data;
}
