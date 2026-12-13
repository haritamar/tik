// Query keys. Everything about one portfolio lives under ["portfolio", id, ...], so switching
// portfolios can drop the old one's cache in one call and a query can never show another
// portfolio's data under the same key. Only the portfolio list itself is outside it.

export const PORTFOLIOS_KEY = ["portfolios"] as const;

/** What the key of everything about one portfolio starts with. */
export const PORTFOLIO_SCOPE = "portfolio";

export function portfolioKey(portfolioId: number | null, ...parts: readonly unknown[]): unknown[] {
  return [PORTFOLIO_SCOPE, portfolioId, ...parts];
}

/**
 * The request option naming the portfolio a query is for: the id from its own key, so a
 * request racing a switch still asks about (and caches under) the portfolio in its key.
 */
export function forPortfolio(portfolioId: number | null) {
  return { params: { header: portfolioId === null ? {} : { "x-tik-portfolio": portfolioId } } };
}

/**
 * The mutations that write many files one by one (an upload, approving the ready ones) start
 * their key with this: while one runs, the data version isn't polled, or every few seconds each
 * file waiting would be previewed again. They refetch everything themselves at the end.
 */
export const MANY_FILES_KEY = ["many-files"] as const;

/** One import with its preview (Data's import cards, and the open counts). */
export function importKey(portfolioId: number | null, importId: number): unknown[] {
  return portfolioKey(portfolioId, "data", "import", importId);
}

/** The portfolio's unfinished files in one list (queued, processing, failed, staged with previews). */
export function pendingKey(portfolioId: number | null): unknown[] {
  return portfolioKey(portfolioId, "data", "pending");
}
