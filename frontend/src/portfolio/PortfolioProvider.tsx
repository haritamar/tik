import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useContext, useEffect, useMemo, useState } from "react";

import { api, setCurrentPortfolio, unwrap } from "../api/client";
import { portfolioKey, PORTFOLIOS_KEY } from "../api/keys";
import type { components } from "../api/schema";
import { setTapped, useTapped } from "../push/tapped";

export type Portfolio = components["schemas"]["PortfolioOut"];

export const PORTFOLIO_KEY = "tik-portfolio";

/** The stored choice of the demo: by name, as every build of it has a new id. */
const DEMO = "demo";
type Choice = number | typeof DEMO;

interface PortfolioState {
  /** The user's own portfolios and those shared with them. */
  portfolios: Portfolio[];
  /** The demo (invented data, read only), when there is one: shown only once it is chosen. */
  demo: Portfolio | null;
  current: Portfolio | null;
  choose: (id: number) => void;
  isLoading: boolean;
  isError: boolean;
  retry: () => void;
}

const PortfolioContext = createContext<PortfolioState | null>(null);

function storedPortfolio(): Choice | null {
  try {
    const stored = window.localStorage.getItem(PORTFOLIO_KEY);
    if (stored === DEMO) return DEMO;
    const value = Number(stored);
    return Number.isInteger(value) && value > 0 ? value : null;
  } catch {
    return null;
  }
}

function rememberPortfolio(id: Choice): void {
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
  const [chosen, setChosen] = useState<Choice | null>(storedPortfolio);

  const portfolios = useMemo(
    () => (portfoliosQuery.data ?? []).filter((p) => !p.is_demo),
    [portfoliosQuery.data],
  );
  const demo = portfoliosQuery.data?.find((p) => p.is_demo) ?? null;
  // A tapped notification's comes before the choice, while the user can open it.
  const tapped = useTapped();
  const current =
    portfolios.find((p) => p.id === tapped) ??
    (chosen === DEMO ? demo : portfolios.find((p) => p.id === chosen)) ??
    portfolios[0] ??
    null;
  const currentId = current?.id ?? null;

  // Set during render (idempotent), so children's first requests already carry it.
  setCurrentPortfolio(currentId);

  const { isLoading, isError, refetch } = portfoliosQuery;

  // The list may be from before the notification, so it is read again: only then is the tapped
  // portfolio the user's choice, or dropped. Choosing another meanwhile wins.
  useEffect(() => {
    if (tapped === null) return;
    let over = false;
    void refetch().then(({ data }) => {
      if (over || data === undefined) return; // no list: signed out, or the page offers to retry
      if (data.some((p) => p.id === tapped && !p.is_demo)) {
        rememberPortfolio(tapped);
        setChosen(tapped);
        queryClient.removeQueries({
          predicate: ({ queryKey: [scope, id] }) => scope === "portfolio" && id !== tapped,
        });
      }
      setTapped(null);
    });
    return () => {
      over = true;
    };
  }, [tapped, refetch, queryClient]);

  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      demo,
      current,
      choose: (id) => {
        // Remembered even when it is shown already: it may be there only in place of another choice.
        const choice = id === demo?.id ? DEMO : id;
        rememberPortfolio(choice);
        setChosen(choice);
        setTapped(null);
        if (id === currentId) return;
        setCurrentPortfolio(id);
        // Drop what was cached for the previous portfolio, so nothing of it can show.
        queryClient.removeQueries({ queryKey: portfolioKey(currentId) });
      },
      isLoading,
      isError,
      retry: () => void refetch(),
    }),
    [portfolios, demo, current, currentId, isLoading, isError, refetch, queryClient],
  );

  return <PortfolioContext.Provider value={value}>{children}</PortfolioContext.Provider>;
}

export function usePortfolio(): PortfolioState {
  const state = useContext(PortfolioContext);
  if (!state) throw new Error("usePortfolio outside PortfolioProvider");
  return state;
}
