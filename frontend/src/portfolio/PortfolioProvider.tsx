import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useContext, useMemo, useState } from "react";

import { api, setCurrentPortfolio, unwrap } from "../api/client";
import { portfolioKey, PORTFOLIOS_KEY } from "../api/keys";
import type { components } from "../api/schema";

export type Portfolio = components["schemas"]["PortfolioOut"];

export const PORTFOLIO_KEY = "tik-portfolio";

interface PortfolioState {
  portfolios: Portfolio[];
  current: Portfolio | null;
  choose: (id: number) => void;
  isLoading: boolean;
  isError: boolean;
  retry: () => void;
}

const PortfolioContext = createContext<PortfolioState | null>(null);

function storedPortfolio(): number | null {
  try {
    const value = Number(window.localStorage.getItem(PORTFOLIO_KEY));
    return Number.isInteger(value) && value > 0 ? value : null;
  } catch {
    return null;
  }
}

function rememberPortfolio(id: number): void {
  try {
    window.localStorage.setItem(PORTFOLIO_KEY, String(id));
  } catch {
    // Storage blocked: the choice lasts for this page only.
  }
}

/** The portfolios the user can open, and the one every request is about. */
export function PortfolioProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const portfoliosQuery = useQuery({
    queryKey: PORTFOLIOS_KEY,
    queryFn: async () => unwrap(await api.GET("/api/portfolios")),
  });
  const [chosen, setChosen] = useState<number | null>(storedPortfolio);

  const portfolios = useMemo(() => portfoliosQuery.data ?? [], [portfoliosQuery.data]);
  const current = portfolios.find((p) => p.id === chosen) ?? portfolios[0] ?? null;
  const currentId = current?.id ?? null;

  // Set during render (idempotent), so children's first requests already carry it.
  setCurrentPortfolio(currentId);

  const { isLoading, isError, refetch } = portfoliosQuery;
  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      current,
      choose: (id) => {
        if (id === currentId) return;
        rememberPortfolio(id);
        setCurrentPortfolio(id);
        setChosen(id);
        // Drop what was cached for the previous portfolio, so nothing of it can show.
        queryClient.removeQueries({ queryKey: portfolioKey(currentId) });
      },
      isLoading,
      isError,
      retry: () => void refetch(),
    }),
    [portfolios, current, currentId, isLoading, isError, refetch, queryClient],
  );

  return <PortfolioContext.Provider value={value}>{children}</PortfolioContext.Provider>;
}

export function usePortfolio(): PortfolioState {
  const state = useContext(PortfolioContext);
  if (!state) throw new Error("usePortfolio outside PortfolioProvider");
  return state;
}
