import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "../api/client";

/** Wording options for a text that names the service people sign in with ("Google"): its `_named`
 * form with the name, or the plain one when the operator named none or it isn't known (yet). */
export function useProviderWording(): { context?: "named"; provider?: string } {
  const { data } = useQuery({
    queryKey: ["sign-in-provider"],
    queryFn: async () => unwrap(await api.GET("/api/auth/provider")),
    staleTime: Infinity,
  });
  return data?.name ? { context: "named", provider: data.name } : {};
}
