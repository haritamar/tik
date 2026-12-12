import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useCallback } from "react";

import { api, unwrap } from "../api/client";
import type { components } from "../api/schema";
import type { Language } from ".";
import { LanguageProvider } from "./LanguageProvider";

export type Me = components["schemas"]["UserOut"];

// Outside ["portfolio", …]: the user is the same whichever portfolio is open.
export const ME_KEY = ["me"] as const;

/**
 * The language is the user's (GET /me), so it follows them to any browser; the toggle
 * saves it with PATCH /me and shows the change at once, putting it back if the save fails.
 * Until the first answer (or without one), the browser's last choice is used.
 */
export function UserLanguageProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const me = useQuery({
    queryKey: ME_KEY,
    queryFn: async () => unwrap(await api.GET("/api/me")),
  });
  const { mutate } = useMutation({
    mutationFn: async (locale: Language) =>
      unwrap(await api.PATCH("/api/me", { body: { locale } })),
    onMutate: async (locale) => {
      await queryClient.cancelQueries({ queryKey: ME_KEY });
      const previous = queryClient.getQueryData<Me>(ME_KEY);
      if (previous) queryClient.setQueryData<Me>(ME_KEY, { ...previous, locale });
      return { previous };
    },
    onError: (_error, _locale, context) => {
      if (context?.previous) queryClient.setQueryData<Me>(ME_KEY, context.previous);
    },
    onSuccess: (user) => {
      queryClient.setQueryData<Me>(ME_KEY, user);
    },
  });
  const save = useCallback(
    (language: Language) => {
      mutate(language);
    },
    [mutate],
  );
  return (
    <LanguageProvider userLanguage={me.data?.locale} onChange={save}>
      {children}
    </LanguageProvider>
  );
}
