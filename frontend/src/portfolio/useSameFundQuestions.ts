import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { forPortfolio, portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import { usePortfolio } from "./PortfolioProvider";

export type SameFundQuestion = components["schemas"]["SameFundOut"];

/**
 * Pairs of entries that look like one fund bought abroad, asked as "the same fund?" (old#495): the
 * portfolio's own, and (an administrator only) those other portfolios hold too. `questions` is
 * undefined while unknown.
 */
export function useSameFundQuestions(): {
  questions: SameFundQuestion[] | undefined;
  isLoading: boolean;
  isError: boolean;
} {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "data", "same-funds"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/same-funds", forPortfolio(portfolioId))),
  });
  return { questions: query.data, isLoading: query.isLoading, isError: query.isLoadingError };
}
