import type { QueryClient } from "@tanstack/react-query";

import { api, isBusy, unwrap } from "./client";
import { forPortfolio, pendingKey, portfolioKey } from "./keys";
import type { components } from "./schema";

export type PendingImports = components["schemas"]["PendingImportsOut"];

/** How often the list is read again while something is waiting for the worker. */
export const POLL_MS = 3000;

export { isBusy } from "./client";

/** Whether files approved together are still being saved (the run is unfinished). */
export function runActive(data: PendingImports | undefined): boolean {
  return data?.run != null && !data.run.finished;
}

/** Whether the worker has something left to do for the portfolio (so the list is worth polling). */
export function inFlight(data: PendingImports | undefined): boolean {
  const c = data?.counts;
  return (
    (c !== undefined && c.queued + c.processing + c.updating + c.saving > 0) || runActive(data)
  );
}

/** What the worker's work shows as: when this changes between two reads, the worker did something. */
export function signature(data: PendingImports): string {
  const c = data.counts;
  const staged = data.imports.filter((i) => i.status === "staged").length;
  const run = data.run;
  const saved = run ? [run.id, run.saved, run.not_saved.length, run.finished ? 1 : 0] : [];
  return [c.queued, c.processing, c.updating, c.saving, c.failed, staged, ...saved].join("/");
}

/** While a run saves files, the rest of the portfolio is read again at most this often. */
const RUN_REFRESH_MS = 30_000;

/** A change that isn't the run's own progress (the worker read files meanwhile, say). */
function otherChange(a: PendingImports, b: PendingImports): boolean {
  const [x, y] = [a.counts, b.counts];
  return x.queued !== y.queued || x.processing !== y.processing || x.failed !== y.failed;
}

const lastRefresh = new Map<number | null, number>();

// When each portfolio's list last changed (the polling slows down after a while without change).
const lastChange = new Map<number | null, number>();

/** How long to wait before the next read: quick at first, then slower while nothing changes. */
export function pollDelay(sinceChangeMs: number): number {
  if (sinceChangeMs < 30_000) return POLL_MS;
  return sinceChangeMs < 120_000 ? 10_000 : 30_000;
}

/**
 * The one request the Data page and the open-questions count share: every unfinished file of
 * the portfolio with its stored preview. Read again every few seconds only while the worker
 * has something to do (slower the longer nothing changes), and never in a burst after an
 * error. When a read shows the worker moved files on, everything else about the portfolio
 * (accounts it made, health, questions, counts) is read again, once.
 */
export function pendingImportsOptions(portfolioId: number | null, client: QueryClient) {
  return {
    queryKey: pendingKey(portfolioId),
    enabled: portfolioId !== null,
    queryFn: async (): Promise<PendingImports> => {
      const before = client.getQueryData<PendingImports>(pendingKey(portfolioId));
      const data = unwrap(await api.GET("/api/imports/pending", forPortfolio(portfolioId)));
      if (!before || signature(before) !== signature(data)) {
        lastChange.set(portfolioId, Date.now());
        // Files saved one by one in a run change the list at every file: the rest is read again
        // when the run starts or ends, and at most every RUN_REFRESH_MS between.
        const midRun = runActive(before) && runActive(data) && before?.run?.id === data.run?.id;
        const due = Date.now() - (lastRefresh.get(portfolioId) ?? 0) >= RUN_REFRESH_MS;
        if (before && (!midRun || due || otherChange(before, data))) {
          lastRefresh.set(portfolioId, Date.now());
          void client.invalidateQueries({
            queryKey: portfolioKey(portfolioId),
            predicate: (q) => q.queryKey[2] !== "data" || q.queryKey[3] !== "pending",
          });
        }
      }
      return data;
    },
    retry: (count: number, error: unknown) => !isBusy(error) && count < 1,
    refetchInterval: (query: {
      state: { data: PendingImports | undefined; error: unknown };
    }): number | false => {
      if (query.state.error)
        return isBusy(query.state.error) || inFlight(query.state.data) ? 10_000 : false;
      if (!inFlight(query.state.data)) return false;
      return pollDelay(Date.now() - (lastChange.get(portfolioId) ?? Date.now()));
    },
  };
}
