import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { forPortfolio, portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import { usePortfolio } from "./PortfolioProvider";

export type KindQuestion = components["schemas"]["KindQuestionOut"];

/**
 * The portfolio's securities that no TASE list has and no source prices, asked as "what is it?"
 * (#36); one that several portfolios hold is listed for an administrator only, in any portfolio. `questions` (the open ones)
 * is undefined while unknown; `answered` are the answers given, which can be changed.
 */
export function useKindQuestions(): {
  questions: KindQuestion[] | undefined;
  answered: KindQuestion[];
  isLoading: boolean;
  isError: boolean;
} {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "data", "kinds"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/kinds", forPortfolio(portfolioId))),
  });
  return {
    questions: query.data?.filter((q) => q.answer === null),
    answered: query.data?.filter((q) => q.answer !== null) ?? [],
    isLoading: query.isLoading,
    isError: query.isLoadingError,
  };
}
