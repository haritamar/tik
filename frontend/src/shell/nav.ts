import type { IconName } from "./icons";

export type PageId =
  "home" | "returns" | "allocation" | "realEstate" | "costs" | "transactions" | "data" | "settings";

export interface PageDef {
  id: PageId;
  path: string;
  /** i18n key of the page's name. */
  label: `nav.${PageId}`;
  icon?: IconName;
}

export const PAGES: readonly PageDef[] = [
  { id: "home", path: "/", label: "nav.home", icon: "home" },
  { id: "returns", path: "/returns", label: "nav.returns", icon: "returns" },
  { id: "allocation", path: "/allocation", label: "nav.allocation", icon: "allocation" },
  { id: "realEstate", path: "/real-estate", label: "nav.realEstate" },
  { id: "costs", path: "/costs", label: "nav.costs" },
  { id: "transactions", path: "/transactions", label: "nav.transactions", icon: "transactions" },
  { id: "data", path: "/data", label: "nav.data" },
  { id: "settings", path: "/settings", label: "nav.settings" },
];

function page(id: PageId): PageDef {
  const found = PAGES.find((p) => p.id === id);
  if (!found) throw new Error(`no page ${id}`);
  return found;
}

/** The desktop header's links (Settings is the avatar). */
export const HEADER_PAGES = PAGES.filter((p) => p.id !== "settings");
/** The phone's bottom tabs, and what the More sheet holds. */
export const TAB_PAGES = (["home", "returns", "allocation", "transactions"] as const).map(page);
export const MORE_PAGES = (["realEstate", "costs", "data", "settings"] as const).map(page);

/** Below 720px every page uses the phone shell. */
export const PHONE_QUERY = "(max-width: 719.98px)";
