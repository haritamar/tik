import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";

import { api, setCurrentPortfolio, unwrap } from "../api/client";
import { PORTFOLIO_SCOPE, PORTFOLIOS_KEY } from "../api/keys";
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
    portfolios.find((p) => p.id === tapped?.id) ??
    (chosen === DEMO ? demo : portfolios.find((p) => p.id === chosen)) ??
    portfolios[0] ??
    null;
  const currentId = current?.id ?? null;

  // Set during render (idempotent), so children's first requests already carry it.
  setCurrentPortfolio(currentId);

  const { isLoading, dataUpdatedAt, refetch } = portfoliosQuery;
  // When the list can't be read again, the page stays, unless what was chosen isn't in it (a
  // portfolio just made or joined): another one, or none, would show as if it was that one.
  const isError =
    portfoliosQuery.isLoadingError ||
    (portfoliosQuery.isError &&
      typeof chosen === "number" &&
      !portfolios.some((p) => p.id === chosen));

  const settle = useCallback(
    (id: number, choice: Choice) => {
      rememberPortfolio(choice);
      setChosen(choice);
      setTapped(null);
      setCurrentPortfolio(id);
      // Drop what was cached for other portfolios, so nothing of them can show.
      queryClient.removeQueries({
        predicate: ({ queryKey: [scope, of] }) => scope === PORTFOLIO_SCOPE && of !== id,
      });
    },
    [queryClient],
  );

  // The list may be from before the notification, so it is read again: once it was (a read that
  // fails leaves it to the next), the tapped portfolio is the user's choice, or dropped. Choosing
  // another meanwhile wins.
  useEffect(() => {
    if (tapped !== null) void refetch();
  }, [tapped, refetch]);
  useEffect(() => {
    if (tapped === null || dataUpdatedAt < tapped.at) return;
    // Once per tap, with writes to the storage and the cache: not for a render.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (portfolios.some((p) => p.id === tapped.id)) settle(tapped.id, tapped.id);
    else setTapped(null);
  }, [tapped, dataUpdatedAt, portfolios, settle]);

  const value = useMemo<PortfolioState>(
    () => ({
      portfolios,
      demo,
      current,
      // Remembered even when it is shown already: it may be there only in place of another choice.
      choose: (id) => {
        settle(id, id === demo?.id ? DEMO : id);
      },
      isLoading,
      isError,
      retry: () => void refetch(),
    }),
    [portfolios, demo, current, isLoading, isError, refetch, settle],
  );

  return <PortfolioContext.Provider value={value}>{children}</PortfolioContext.Provider>;
}

export function usePortfolio(): PortfolioState {
  const state = useContext(PortfolioContext);
  if (!state) throw new Error("usePortfolio outside PortfolioProvider");
  return state;
}
