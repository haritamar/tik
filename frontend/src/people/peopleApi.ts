import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap, unwrapEmpty } from "../api/client";
import type { components } from "../api/schema";
import { useMe } from "../auth/useMe";
import { useRereadOnNotification } from "../push/opened";

// Who may sign in to this hosted tik, and the invited people waiting for an admin (admins only).

export type Person = components["schemas"]["PersonOut"];
export type AccessRequest = components["schemas"]["AccessRequestOut"];

export const PEOPLE_KEY = ["people"] as const;

/** Asked for only by an admin of a hosted tik; anyone else would be refused. */
export function usePeople() {
  const me = useMe().data;
  useRereadOnNotification(PEOPLE_KEY);
  return useQuery({
    queryKey: PEOPLE_KEY,
    enabled: me?.is_admin === true && !me.is_local,
    // A request may come in while the tab is open; a tap on its notification comes back here.
    refetchOnWindowFocus: "always",
    queryFn: async () => unwrap(await api.GET("/api/people")),
  });
}

export function usePeopleChanges() {
  const client = useQueryClient();
  // Also when refused: someone else changed the list meanwhile. Refusing a request or removing a
  // person takes invitations away, which the portfolios' member lists show.
  const onSettled = async () => {
    void client.invalidateQueries({
      predicate: ({ queryKey: key }) => key[0] === "portfolio" && key[3] === "members",
    });
    await client.invalidateQueries({ queryKey: PEOPLE_KEY });
  };
  const add = useMutation({
    mutationFn: async (email: string) => {
      unwrapEmpty(await api.POST("/api/people", { body: { email } }));
    },
    onSettled,
  });
  const remove = useMutation({
    mutationFn: async (id: number) => {
      unwrapEmpty(
        await api.DELETE("/api/people/{person_id}", { params: { path: { person_id: id } } }),
      );
    },
    onSettled,
  });
  const approve = useMutation({
    mutationFn: async (email: string) => {
      unwrapEmpty(await api.POST("/api/people/requests/approve", { body: { email } }));
    },
    onSettled,
  });
  const refuse = useMutation({
    mutationFn: async (email: string) => {
      unwrapEmpty(await api.POST("/api/people/requests/refuse", { body: { email } }));
    },
    onSettled,
  });
  return { add, remove, approve, refuse };
}
