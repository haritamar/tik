import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { forPortfolio, portfolioKey } from "../api/keys";
import { pendingImportsOptions } from "../api/pendingImports";
import type { components } from "../api/schema";
import { usePortfolio } from "./PortfolioProvider";
import { useCurrencyQuestions } from "./useCurrencyQuestions";
import { useSecurityQuestions } from "./useSecurityQuestions";
import { useSuggestionQuestions } from "./useSuggestionQuestions";

type Schemas = components["schemas"];

/** What tik waits on the portfolio for, in two parts, so every page counts them the same way. */
export interface OpenCounts {
  /**
   * Suggested quiet periods, one per transfer out waiting for an answer, one per pension
   * account whose investment track is asked about, one per emptied account asked about as closed,
   * one per change in units asked about as a split or a trade, and (an administrator only) one per
   * security whose currency is unknown, in any portfolio, one per thing a report says about a
   * security that others hold too, and one per value people suggest for a security; one per pair of entries that look like one fund bought
   * abroad; and one per security that no list has ("what is it?").
   */
  questions: number;
  /**
   * Files held for an answer about their unknown actions (one question each): those assigned
   * to an account (`held_imports`) and those still waiting for one.
   */
  heldFiles: number;
  /** Accounts whose expected report is overdue (a held file is counted as one, not here). */
  stale: number;
}

/**
 * The counts the server sends (`GET /api/health/open-counts`, old#557), counted there from the same
 * checks the Data page lists and stored with them, so a page asks once instead of once per check.
 */
export function fromServer(counts: Schemas["OpenCountsOut"]): OpenCounts {
  return { questions: counts.questions, heldFiles: counts.held_files, stale: counts.stale };
}

/** Everything open that the Data page asks about: its questions and held files. */
export function totalOpen(counts: OpenCounts): number {
  return counts.questions + counts.heldFiles;
}

/** What Data's badge counts: the open questions, and the accounts whose report is overdue. */
export function totalAttention(counts: OpenCounts): number {
  return totalOpen(counts) + counts.stale;
}

/** The two counts for the portfolio shown; null while unknown. */
export function useOpenCounts(): OpenCounts | null {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  const { questions: currencies } = useCurrencyQuestions();
  const { questions: facts } = useSecurityQuestions();
  const { questions: suggested } = useSuggestionQuestions();
  const client = useQueryClient();
  // One request for every check the badge counts (the same-fund pairs among them).
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "open-questions"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      fromServer(unwrap(await api.GET("/api/health/open-counts", forPortfolio(portfolioId)))),
  });
  // A staged file without an account isn't in any account's held_imports: its stored preview comes
  // in the Data page's one list (the same query, so it is read once and follows the polling).
  const pending = useQuery(pendingImportsOptions(portfolioId, client));
  if (!query.data || !currencies || !facts || !suggested) return null;
  const heldWithoutAccount = (pending.data?.imports ?? []).filter(
    (imp) =>
      imp.status === "staged" &&
      imp.account_id === null &&
      (imp.preview?.unknown_actions.length ?? 0) > 0,
  ).length;
  return {
    ...query.data,
    heldFiles: query.data.heldFiles + heldWithoutAccount,
    questions: query.data.questions + currencies.length + facts.length + suggested.length,
  };
}

/**
 * How many questions tik has for the portfolio (Data's badge, and the count on Data): the
 * questions and the held files together. Null while unknown, so no badge shows.
 */
export function useOpenQuestions(): number | null {
  const counts = useOpenCounts();
  return counts === null ? null : totalOpen(counts);
}

/** The number on Data's badge: open questions and overdue accounts. Null while unknown. */
export function useDataAttention(): number | null {
  const counts = useOpenCounts();
  return counts === null ? null : totalAttention(counts);
}
