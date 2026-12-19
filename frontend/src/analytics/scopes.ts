import type { AccountOut, Group } from "./queries";

/** The groups in the order they show. */
export const GROUPS = [
  "investments",
  "retirement",
  "real_estate",
] as const satisfies readonly Group[];

/** What a page with a group picker shows: everything, or one group. */
export type ScopeChoice = "all" | Group;

/** The choice a link carries (`?scope=`); anything else is the whole portfolio. */
export function scopeOf(param: string | null): ScopeChoice {
  return GROUPS.find((g) => g === param) ?? "all";
}

/** The groups to offer: "Real estate" only where an account is in it (or it is chosen). */
export function groupsIn(
  accounts: readonly AccountOut[] | undefined,
  chosen: ScopeChoice = "all",
): Group[] {
  return GROUPS.filter(
    (g) => g !== "real_estate" || chosen === g || accounts?.some((a) => a.group === g),
  );
}
