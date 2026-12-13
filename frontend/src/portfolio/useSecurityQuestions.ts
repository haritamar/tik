import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import { useMe } from "../auth/useMe";
import { usePortfolio } from "./PortfolioProvider";

export type SecurityQuestion = components["schemas"]["SecurityQuestionOut"];

/**
 * What reports say about securities that others hold too, in every portfolio (old#335): only the
 * administrator decides, and for anyone else there are none. `questions` (the open ones) is
 * undefined while unknown; `answered` are the answers that can be changed back.
 */
export function useSecurityQuestions(): {
  questions: SecurityQuestion[] | undefined;
  answered: SecurityQuestion[];
  isLoading: boolean;
  isError: boolean;
} {
  const { current } = usePortfolio();
  const portfolioId = current?.id ?? null;
  // Not in the demo: they are about real portfolios, and nothing is answered there.
  const isDemo = current?.is_demo === true;
  const asked = useMe().data?.is_admin === true && portfolioId !== null && !isDemo;
  const query = useQuery({
    queryKey: portfolioKey(portfolioId, "security-questions"),
    enabled: asked,
    // Someone else's import may ask one while the tab is open.
    refetchOnWindowFocus: true,
    queryFn: async () => unwrap(await api.GET("/api/admin/security-questions")),
  });
  const all = asked ? query.data : [];
  return {
    questions: all?.filter((q) => q.status === "pending"),
    answered: all?.filter((q) => q.status !== "pending") ?? [],
    isLoading: query.isLoading,
    // Not a failed refetch: what loaded before still shows.
    isError: asked && query.isLoadingError,
  };
}
