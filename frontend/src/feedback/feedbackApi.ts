import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";

export type FeedbackIn = components["schemas"]["FeedbackIn"];
export type FeedbackItem = components["schemas"]["FeedbackItemOut"];
export type ErrorItem = components["schemas"]["ErrorItemOut"];
export type ErrorKind = components["schemas"]["ErrorKind"];

// Not about one portfolio: a user's feedback is theirs wherever they are.
const MINE_KEY = ["feedback", "mine"] as const;
const HEALTH_KEY = ["health"] as const;

/** The caller's own items and the errors their actions caused, newest first. */
export function useMyFeedback() {
  return useQuery({
    queryKey: MINE_KEY,
    queryFn: async () => unwrap(await api.GET("/api/feedback/mine")),
  });
}

/** The app's version as the server reports it (its commit, else the package version). */
export function useAppVersion(enabled: boolean): string | undefined {
  const health = useQuery({
    queryKey: HEALTH_KEY,
    enabled,
    staleTime: Infinity,
    queryFn: async () => unwrap(await api.GET("/api/health")),
  });
  const version = health.data?.commit ?? health.data?.version;
  return version !== undefined && /^[A-Za-z0-9._+-]{1,64}$/.test(version) ? version : undefined;
}

export function useSendFeedback() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (body: FeedbackIn) => unwrap(await api.POST("/api/feedback", { body })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: MINE_KEY });
    },
  });
}

export function useDeleteFeedback() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      const result = await api.DELETE("/api/feedback/{feedback_id}", {
        params: { path: { feedback_id: id } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: MINE_KEY });
    },
  });
}
