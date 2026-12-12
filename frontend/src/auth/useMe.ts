import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";
import { ME_KEY } from "../i18n/UserLanguageProvider";

/** Who is signed in (the same query the language follows). */
export function useMe() {
  return useQuery({
    queryKey: ME_KEY,
    queryFn: async () => unwrap(await api.GET("/api/me")),
  });
}

/** Whether to hide what only an admin may do: only once the server says this user isn't one. */
export function useNotAdmin(): boolean {
  return useMe().data?.is_admin === false;
}
