import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap, unwrapEmpty } from "../api/client";
import type { components } from "../api/schema";

export type Consent = components["schemas"]["ConsentOut"];
export type ConsentPortfolio = components["schemas"]["ConsentPortfolioOut"];
export type ConsentConnection = components["schemas"]["ConsentConnectionOut"];
export type ConsentBody = components["schemas"]["ConsentIn"];
export type Connection = components["schemas"]["ConnectionOut"];
export type Permission = components["schemas"]["Permission"];

/** The two kinds of reading are all the connector offers so far; any other permission has no words yet. */
export const KNOWN_PERMISSIONS: readonly Permission[] = ["read", "details"];

const CONNECTIONS_KEY = ["me", "connections"] as const;

/** What an assistant asks for, kept for the person only for 10 minutes. Not asked again on its own. */
export function useConnectRequest(key: string) {
  return useQuery({
    queryKey: ["connector", "request", key],
    retry: false,
    staleTime: Infinity,
    refetchOnMount: false,
    queryFn: async () =>
      unwrap(await api.GET("/api/connector/requests/{key}", { params: { path: { key } } })),
  });
}

/** Agreeing or declining answers once, with the address to send the person to. */
export function useAnswerRequest(key: string) {
  const client = useQueryClient();
  const agree = useMutation({
    mutationFn: async (body: ConsentBody) =>
      unwrap(
        await api.POST("/api/connector/requests/{key}/agree", { params: { path: { key } }, body }),
      ).address,
    onSettled: () => {
      void client.invalidateQueries({ queryKey: CONNECTIONS_KEY });
    },
  });
  const decline = useMutation({
    mutationFn: async () =>
      unwrap(await api.POST("/api/connector/requests/{key}/decline", { params: { path: { key } } }))
        .address,
  });
  return { agree, decline };
}

/** The signed-in person's own connections, of every portfolio. */
export function useConnections(enabled: boolean) {
  return useQuery({
    queryKey: CONNECTIONS_KEY,
    enabled,
    queryFn: async () => unwrap(await api.GET("/api/connector/connections")),
  });
}

/** Turns a permission off, or ends a connection; the lists that show them are read again. */
export function useConnectionChanges() {
  const client = useQueryClient();
  const done = async () => {
    await client.invalidateQueries({ queryKey: CONNECTIONS_KEY });
    // The members list says whether an assistant may read the portfolio's details.
    await client.invalidateQueries({
      queryKey: ["portfolio"],
      predicate: ({ queryKey }) => queryKey[2] === "settings",
    });
  };
  const turnOff = useMutation({
    mutationFn: async ({ id, permission }: { id: number; permission: Permission }) => {
      unwrapEmpty(
        await api.PATCH("/api/connector/connections/{connection_id}", {
          params: { path: { connection_id: id } },
          body: { turn_off: permission },
        }),
      );
    },
    onSettled: done,
  });
  const disconnect = useMutation({
    mutationFn: async (id: number) => {
      unwrapEmpty(
        await api.DELETE("/api/connector/connections/{connection_id}", {
          params: { path: { connection_id: id } },
        }),
      );
    },
    onSettled: done,
  });
  return { turnOff, disconnect };
}
