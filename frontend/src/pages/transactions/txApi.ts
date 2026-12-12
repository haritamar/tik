import { keepPreviousData, useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { usePortfolioScope, useStagedPreviews } from "../dataPage/dataApi";
import { importFlow } from "../dataPage/importFlow";
import type { Query } from "./filters";

export type Transaction = components["schemas"]["TransactionOut"];
export type TransactionPage = components["schemas"]["TransactionPage"];

/** One page of the filtered rows with the totals of all of them. The last page stays shown
 * while the next loads, so paging and typing don't flash the table away. */
export function useTransactions(query: Query, enabled = true) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "transactions", query),
    enabled: enabled && portfolioId !== null,
    placeholderData: keepPreviousData,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/transactions", {
          params: { ...forPortfolio(portfolioId).params, query },
        }),
      ),
  });
}

/** Files held for an answer (an action tik doesn't know): their rows aren't in the list. The
 * same count the Data page shows. */
export function useHeldFiles(): { files: number; rows: number } {
  const { imports } = useStagedPreviews();
  const held = imports.filter((imp) => importFlow(imp).held);
  return { files: held.length, rows: held.reduce((sum, imp) => sum + (imp.rows ?? 0), 0) };
}
