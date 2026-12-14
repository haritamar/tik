import { useCallback } from "react";

import type { components } from "../api/schema";
import { useLanguage } from "../i18n/LanguageProvider";
import { useSecurities } from "./queries";

// A security is shown by its official name in the UI's language where TASE's lists have one, else
// by the report's name (the API decides: `display_names`). Every screen reads it from the
// securities list, where `name` is the one to show; a name that comes with other data (a note, a
// question) is the report's, so it goes through `useSecurityName`.

interface Named {
  display_names: components["schemas"]["DisplayNamesOut"];
}

/** Gives the name to show for a security by its id, else the name given with it. */
export type SecurityNamer = (id: unknown, reported: string) => string;

/** The name to show for a security by its id; `reported` until (or unless) the list has it. */
export function useSecurityName(): SecurityNamer {
  const { data } = useSecurities();
  return useCallback((id, reported) => data?.find((s) => s.id === id)?.name ?? reported, [data]);
}

/** The name to show for a security the list may not have (an administrator's question). */
export function useShownName(): (security: Named) => string {
  const { language } = useLanguage();
  return useCallback((security) => security.display_names[language], [language]);
}
