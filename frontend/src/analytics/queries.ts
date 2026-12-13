import {
  hashKey,
  keepPreviousData,
  type QueryKey,
  useQueries,
  useQuery,
} from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { forPortfolio, portfolioKey } from "../api/keys";
import type { components } from "../api/schema";
import type { Language } from "../i18n";
import { useLanguage } from "../i18n/LanguageProvider";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import type { SeriesFreq } from "./range";

export type SummaryOut = components["schemas"]["SummaryOut"];
export type SummaryLine = components["schemas"]["SummaryLineOut"];
export type ReturnsOut = components["schemas"]["ReturnsOut"];
export type TagReturn = components["schemas"]["TagReturnOut"];
export type SeriesOut = components["schemas"]["SeriesOut"];
export type AllocationOut = components["schemas"]["AllocationOut"];
export type AccountOut = components["schemas"]["AccountOut"];
/** A security as the screens use it: `name` is the one to show (see `securityNames.ts`). */
export type Security = components["schemas"]["SecurityOut"] & { report_name: string };
export type AccountHealth = components["schemas"]["AccountHealthOut"];
export type View = components["schemas"]["View"];
export type Group = components["schemas"]["PortfolioGroup"];

/** What a page shows: the whole portfolio, one group, or one account. */
export interface Scope {
  group?: Group;
  account_id?: number;
}

export interface Lens {
  currency: string;
  view: View;
}

export const DEFAULT_LENS: Lens = { currency: "ILS", view: "net" };

function scopeQuery(scope: Scope): Scope {
  return {
    ...(scope.group ? { group: scope.group } : {}),
    ...(scope.account_id !== undefined ? { account_id: scope.account_id } : {}),
  };
}

function usePortfolioId(): number | null {
  return usePortfolio().current?.id ?? null;
}

/**
 * Keeps the previous figures on screen while a new period loads (old#287), but only when the period
 * (the key's last part) is all that changed: another scope, currency or view starts from a skeleton
 * rather than showing figures that belong to something else.
 */
function keepAcrossPeriod(queryKey: QueryKey) {
  const rest = hashKey(queryKey.slice(0, -1));
  return <T>(previous: T | undefined, previousQuery?: { queryKey: QueryKey }) =>
    previousQuery && hashKey(previousQuery.queryKey.slice(0, -1)) === rest ? previous : undefined;
}

export function useSummary(lens: Lens = DEFAULT_LENS, group?: Group) {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "analytics", "summary", lens, group ?? null),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/summary", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { ...lens, ...(group ? { group } : {}) },
          },
        }),
      ),
  });
}

/** `start`: the day the whole-period figures run from (the calendar years don't move). */
export function useReturnsByYear(lens: Lens, scope: Scope = {}, start: string | null = null) {
  const portfolioId = usePortfolioId();
  const queryKey = portfolioKey(
    portfolioId,
    "analytics",
    "returns",
    "year",
    lens,
    scopeQuery(scope),
    start,
  );
  return useQuery({
    queryKey,
    enabled: portfolioId !== null,
    placeholderData: keepAcrossPeriod(queryKey),
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/returns", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { by: "year", ...lens, ...scopeQuery(scope), ...(start ? { start } : {}) },
          },
        }),
      ),
  });
}

/** Each tag's value and return across the scope, then the untagged and cash lines. */
export function useReturnsByTag(
  lens: Lens,
  scope: Scope = {},
  enabled = true,
  start: string | null = null,
) {
  const portfolioId = usePortfolioId();
  const queryKey = portfolioKey(
    portfolioId,
    "analytics",
    "returns",
    "tag",
    lens,
    scopeQuery(scope),
    start,
  );
  return useQuery({
    queryKey,
    enabled: portfolioId !== null && enabled,
    placeholderData: keepAcrossPeriod(queryKey),
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/returns", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { by: "tag", ...lens, ...scopeQuery(scope), ...(start ? { start } : {}) },
          },
        }),
      ),
  });
}

export function useValueSeries(
  start: string | null,
  lens: Lens,
  scope: Scope = {},
  securityId: number | null = null,
  options: {
    end?: string | null;
    freq?: SeriesFreq;
    enabled?: boolean;
    /** Keep showing the previous range's series while the next one loads. */
    keepPrevious?: boolean;
  } = {},
) {
  const portfolioId = usePortfolioId();
  const { end = null, freq = "month", enabled = true, keepPrevious = false } = options;
  return useQuery({
    queryKey: portfolioKey(
      portfolioId,
      "analytics",
      "value-series",
      start,
      end,
      freq,
      lens.currency,
      scopeQuery(scope),
      securityId,
    ),
    enabled: portfolioId !== null && enabled,
    ...(keepPrevious ? { placeholderData: keepPreviousData } : {}),
    queryFn: async () => ({
      // The frequency it was fetched at, so a kept-over series is still labelled correctly.
      freq,
      ...unwrap(
        await api.GET("/api/analytics/value-series", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: {
              currency: lens.currency,
              ...(start ? { start } : {}),
              ...(end ? { end } : {}),
              freq,
              ...scopeQuery(scope),
              ...(securityId !== null ? { security_id: securityId } : {}),
            },
          },
        }),
      ),
    }),
  });
}

export function useAllocation(
  currency: string,
  scope: Scope = {},
  { enabled = true }: { enabled?: boolean } = {},
) {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "analytics", "allocation", currency, scopeQuery(scope)),
    enabled: enabled && portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/allocation", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { currency, ...scopeQuery(scope) },
          },
        }),
      ),
  });
}

export function useAccounts() {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "accounts"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/accounts", forPortfolio(portfolioId))),
  });
}

const named =
  (language: Language) =>
  (list: components["schemas"]["SecurityOut"][]): Security[] =>
    list.map((s) => ({ ...s, name: s.display_names[language], report_name: s.name }));
// One function per language, kept, so the list is worked out again only when it changes.
const NAMED = { he: named("he"), en: named("en") };

export function useSecurities() {
  const portfolioId = usePortfolioId();
  const { language } = useLanguage();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "securities"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/securities", forPortfolio(portfolioId))),
    select: NAMED[language],
  });
}

export function useAccountsHealth() {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "health", "accounts"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/accounts", forPortfolio(portfolioId))),
  });
}

function securityReturnsOptions(
  portfolioId: number | null,
  accountId: number | null,
  lens: Lens,
  start: string | null = null,
) {
  return {
    queryKey: portfolioKey(portfolioId, "analytics", "returns", "security", lens, accountId, start),
    enabled: portfolioId !== null && accountId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/returns", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: {
              by: "security" as const,
              ...lens,
              ...(accountId !== null ? { account_id: accountId } : {}),
              ...(start ? { start } : {}),
            },
          },
        }),
      ),
  };
}

/** Each security's return inside one account (before account fees), when `accountId` is set. */
export function useSecurityReturns(
  accountId: number | null,
  lens: Lens = DEFAULT_LENS,
  start: string | null = null,
) {
  return useQuery(securityReturnsOptions(usePortfolioId(), accountId, lens, start));
}

/** The same for several accounts at once (the rows a table has open). */
export function useSecurityReturnsOf(accountIds: readonly number[], lens: Lens = DEFAULT_LENS) {
  const portfolioId = usePortfolioId();
  return useQueries({
    queries: accountIds.map((id) => securityReturnsOptions(portfolioId, id, lens)),
  });
}

/**
 * Every security's years in a scope come in one request (`by=security&yearly=true`: years in
 * `rows`, the whole history in `all_time`), shared by every security asked for in that scope;
 * each query keeps its own security's rows.
 */
function securityYearsOptions(
  portfolioId: number | null,
  securityId: number | null,
  lens: Lens,
  scope: Scope,
) {
  return {
    queryKey: portfolioKey(
      portfolioId,
      "analytics",
      "returns",
      "security-years",
      lens,
      scopeQuery(scope),
    ),
    enabled: portfolioId !== null && securityId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/returns", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { by: "security" as const, yearly: true, ...lens, ...scopeQuery(scope) },
          },
        }),
      ),
    select: (all: ReturnsOut): ReturnsOut => ({
      ...all,
      rows: all.rows.filter((r) => r.security_id === securityId),
      all_time: all.all_time.filter((r) => r.security_id === securityId),
    }),
  };
}

/** One security's returns by year (before account fees), across the scope's accounts. */
export function useSecurityYears(securityId: number | null, lens: Lens, scope: Scope = {}) {
  return useQuery(securityYearsOptions(usePortfolioId(), securityId, lens, scope));
}

/** The same for several securities in one scope (an account's open rows). */
export function useSecurityYearsOf(securityIds: readonly number[], lens: Lens, scope: Scope = {}) {
  const portfolioId = usePortfolioId();
  return useQueries({
    queries: securityIds.map((id) => securityYearsOptions(portfolioId, id, lens, scope)),
  });
}

/** A security's buys and sells (newest first), for the drawer's markers. */
export function useSecurityTrades(securityId: number | null, accountId: number | null) {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "transactions", "trades", securityId, accountId),
    enabled: portfolioId !== null && securityId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/transactions", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: {
              ...(securityId !== null ? { security_id: securityId } : {}),
              ...(accountId !== null ? { account_id: accountId } : {}),
              type: ["BUY", "SELL"],
              page_size: 500,
            },
          },
        }),
      ),
  });
}

export type CostsOut = components["schemas"]["CostsOut"];

export function useCosts(currency: string, scope: Scope = {}) {
  const portfolioId = usePortfolioId();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "analytics", "costs", currency, scopeQuery(scope)),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/analytics/costs", {
          params: {
            ...forPortfolio(portfolioId).params,
            query: { currency, ...scopeQuery(scope) },
          },
        }),
      ),
  });
}
