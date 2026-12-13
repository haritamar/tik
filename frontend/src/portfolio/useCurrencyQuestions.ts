import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import { useMe } from "../auth/useMe";
import { usePortfolio } from "./PortfolioProvider";

export type CurrencyQuestion = components["schemas"]["CurrencyQuestionOut"];

/**
 * Securities whose currency is unknown, in every portfolio: a currency is shared, so only the
 * administrator is asked, and for anyone else there are none. `questions` is undefined while unknown.
 * Keyed under the portfolio shown only so that whatever refetches it (an import) refetches these.
 */
export function useCurrencyQuestions(): {
  questions: CurrencyQuestion[] | undefined;
  isLoading: boolean;
  isError: boolean;
} {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  // Not in the demo: they are about real portfolios, and nothing is answered there.
  const isDemo = current?.is_demo === true;
  const asked = useMe().data?.is_admin === true && portfolioId !== null && !isDemo;
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "currency-questions"),
    enabled: asked,
    // Someone else's import may ask one while the tab is open.
    refetchOnWindowFocus: true,
    queryFn: async () => unwrap(await api.GET("/api/admin/currency-questions")),
  });
  return {
    questions: asked ? query.data : [],
    isLoading: query.isLoading,
    // Not a failed refetch: what loaded before still shows.
    isError: asked && query.isLoadingError,
  };
}
