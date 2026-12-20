import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import { useMe } from "../auth/useMe";
import { usePortfolio } from "./PortfolioProvider";

export type SuggestionQuestion = components["schemas"]["SuggestionQuestionOut"];

/**
 * Values that people suggest for securities every portfolio shares (#308): only the administrator
 * decides, and for anyone else there are none. `questions` (those waiting) is undefined while
 * unknown; `answered` are the answers that can be changed back.
 */
export function useSuggestionQuestions(): {
  questions: SuggestionQuestion[] | undefined;
  answered: SuggestionQuestion[];
  isLoading: boolean;
  isError: boolean;
} {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  // Not in the demo: they are about real portfolios, and nothing is answered there.
  const isDemo = current?.is_demo === true;
  const asked = useMe().data?.is_admin === true && portfolioId !== null && !isDemo;
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "suggestion-questions"),
    enabled: asked,
    // Someone may send one while the tab is open.
    refetchOnWindowFocus: true,
    queryFn: async () => unwrap(await api.GET("/api/admin/suggestions")),
  });
  const all = asked ? query.data : [];
  return {
    questions: all?.filter((q) => q.status === "waiting"),
    answered: all?.filter((q) => q.status !== "waiting") ?? [],
    isLoading: query.isLoading,
    // Not a failed refetch: what loaded before still shows.
    isError: asked && query.isLoadingError,
  };
}
