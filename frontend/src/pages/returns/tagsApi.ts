import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { usePortfolioScope } from "../dataPage/dataApi";

export type Tag = components["schemas"]["TagOut"];

/** The portfolio's tags, each with the securities it labels. */
export function useTags() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "tags"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/tags", forPortfolio(portfolioId))),
  });
}

/** Changes to tags. A tag moves the by-tag returns: every query of the portfolio is refetched. */
export function useTagEdits() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
  const base = forPortfolio(portfolioId).params;
  const create = useMutation({
    mutationFn: async (name: string) =>
      unwrap(await api.POST("/api/tags", { params: base, body: { name } })),
    onSuccess: refresh,
  });
  const rename = useMutation({
    mutationFn: async ({ id, name }: { id: number; name: string }) =>
      unwrap(
        await api.PATCH("/api/tags/{tag_id}", {
          params: { ...base, path: { tag_id: id } },
          body: { name },
        }),
      ),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: async (id: number) => {
      const result = await api.DELETE("/api/tags/{tag_id}", {
        params: { ...base, path: { tag_id: id } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
  const setOn = useMutation({
    mutationFn: async ({ securityId, tagIds }: { securityId: number; tagIds: number[] }) =>
      unwrap(
        await api.PUT("/api/securities/{security_id}/tags", {
          params: { ...base, path: { security_id: securityId } },
          body: { tag_ids: tagIds },
        }),
      ),
    onSuccess: refresh,
  });
  return { create, rename, remove, setOn };
}
