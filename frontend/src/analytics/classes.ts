import type { TFunction } from "i18next";

import type { components } from "../api/schema";
import type { DonutSlice } from "../charts/Donut";
import { seriesColor } from "../charts/palette";
import type { Language } from "../i18n";
import { formatMoney, formatPercent } from "../lib/format";
import { token } from "../theme/theme";

// What a holding is made of, as the allocation page and Home word it. The shares and values come
// from the backend (its by_class, by_region ... and each holding's parts); nothing is summed here.

type S = components["schemas"];
export type AssetClass = S["AssetClass"];
export type Region = S["Region"];
export type Style = S["Style"];
export type Allocation = S["AllocationOut"];
export type ClassSlice = S["ClassSliceOut"];
export type DimSlice = S["DimSliceOut"];
export type ClassPart = S["HoldingClassPartOut"];
export type ManagerOut = S["ManagerOut"];

/** The classes in the order the donut shows them: each keeps its colour whatever else is held. */
export const CLASS_ORDER: readonly AssetClass[] = [
  "stocks",
  "bonds",
  "money_market",
  "cash",
  "crypto",
  "commodities",
  "real_estate",
  "unclassified",
];

export const REGIONS: readonly Region[] = [
  "israel",
  "north_america",
  "europe",
  "asia_pacific",
  "emerging",
  "global",
  "abroad",
  "none",
  "unclassified",
];

export const STYLES: readonly Style[] = [
  "broad",
  "sector",
  "size",
  "single_stock",
  "government",
  "corporate",
  "mixed_bonds",
  "leveraged",
  "none",
  "unclassified",
];

/** The classes a manager can tag a security with ("unclassified" is not a choice). */
export const TAGGABLE_CLASSES: readonly AssetClass[] = CLASS_ORDER.filter(
  (c) => c !== "unclassified",
);
export const TAGGABLE_REGIONS: readonly Region[] = REGIONS.filter((r) => r !== "unclassified");
export const TAGGABLE_STYLES: readonly Style[] = STYLES.filter((s) => s !== "unclassified");

/** A class's colour: a fixed place in the series palette; unclassified is the muted one. */
export function classColor(key: string): string {
  const i = CLASS_ORDER.indexOf(key as AssetClass);
  return key === "unclassified" || i < 0 ? token("muted") : seriesColor(i);
}

/** The slices of a view that is not by class: palette in order, "unclassified" muted. */
function dimColor(key: string, index: number): string {
  return key === "unclassified" ? token("muted") : seriesColor(index);
}

interface Format {
  language: Language;
  currency: string;
  t: TFunction;
}

function shareText(share: number | null, f: Format): string {
  return share === null ? "—" : formatPercent(share, f.language);
}

/** The class donut: every class but leverage (a line of its own), shares of the exposure. */
export function classSlices(allocation: Allocation, f: Format): DonutSlice[] {
  return allocation.by_class
    .filter((c) => c.key !== "leverage")
    .map((c) => {
      return {
        key: c.key,
        label: f.t(`classification.class.${c.key}`),
        weight: c.share ?? 0,
        display: shareText(c.share, f),
        amount: formatMoney(c.value, f.currency, f.language),
        color: classColor(c.key),
        ...(c.key === "bonds" && c.guaranteed_share !== null && c.guaranteed_share > 0
          ? {
              note: f.t("allocation.guaranteedOf", {
                share: formatPercent(c.guaranteed_share, f.language),
              }),
            }
          : {}),
      };
    });
}

/**
 * What the classes add up to when funds use leverage (a fraction above 1, so 1.12 reads 112%);
 * null when there is no leverage, so no line is shown.
 */
export function classesSum(allocation: Allocation): number | null {
  const share = allocation.by_class.find((c) => c.key === "leverage")?.share ?? null;
  return share !== null && share < 0 ? 1 - share : null;
}

/** The unclassified part of the exposure, as a share (0 when there is none). */
export function unclassifiedShare(allocation: Allocation): number {
  return allocation.by_class.find((c) => c.key === "unclassified")?.share ?? 0;
}

/** A manager slice's name: the name as first seen (for a direct holding, the caller gives the
 * security's name to show), or what its kind says. */
export function managerLabel(slice: Pick<DimSlice, "key" | "name">, t: TFunction): string {
  if (slice.name) return slice.name;
  if (slice.key.startsWith("institution:"))
    return t(`data.institutions.${slice.key.slice("institution:".length)}`, {
      defaultValue: slice.key,
    });
  // Keys are opaque ("direct:<id>" for a share held directly): the name wins, else the kind.
  const kind = slice.key.split(":")[0] ?? slice.key;
  return t(`classification.managerKind.${kind}`, { defaultValue: slice.key });
}

export function dimSlices(
  source: readonly DimSlice[],
  dim: "region" | "style" | "manager",
  f: Format,
  securityNames: ReadonlyMap<number, string> = new Map(),
): DonutSlice[] {
  return source.map((x, i) => ({
    key: x.key,
    label:
      dim === "manager"
        ? managerLabel({ key: x.key, name: securityNames.get(x.security_id ?? -1) ?? x.name }, f.t)
        : f.t(`classification.${dim}.${x.key}`),
    weight: x.share ?? 0,
    display: shareText(x.share, f),
    amount: formatMoney(x.value, f.currency, f.language),
    color: dimColor(x.key, i),
  }));
}

/** Whether a holding's class parts include an unknown part. */
export function isUnclassified(h: Pick<S["HoldingOut"], "classes" | "security_id">): boolean {
  return h.security_id !== null && h.classes.some((c) => c.asset_class === "unclassified");
}

/**
 * How much of a holding is unclassified: "full" when every part is (leverage aside), "partly"
 * with the unclassified part's share of the holding (null when the holding has no value to
 * divide by), or null when no part is unclassified (or the holding is no security).
 */
export function unclassifiedPart(
  h: Pick<S["HoldingOut"], "classes" | "security_id">,
): { kind: "full" } | { kind: "partly"; share: number | null } | null {
  if (!isUnclassified(h)) return null;
  const parts = h.classes.filter((c) => c.asset_class !== "leverage");
  if (parts.every((c) => c.asset_class === "unclassified")) return { kind: "full" };
  const part = parts.find((c) => c.asset_class === "unclassified");
  return { kind: "partly", share: part?.share_of_holding ?? null };
}

/**
 * "Stocks", or "Mixed: 60% stocks · 40% bonds"; null for a holding with no parts (a loan).
 * `share` words a part's share (the caller knows whether it has a fraction or percent points).
 */
export function classText<P extends { asset_class: string }>(
  classes: readonly P[],
  t: TFunction,
  share: (part: P) => string,
): string | null {
  const parts = classes.filter((c) => c.asset_class !== "leverage");
  if (parts.length === 0) return null;
  const [first] = parts;
  if (parts.length === 1 && first) return t(`classification.class.${first.asset_class}`);
  const text = parts
    .map((p) =>
      t("classification.part", {
        share: share(p),
        name: t(`classification.classLower.${p.asset_class}`),
      }),
    )
    .join(" · ");
  return t("classification.mixed", { parts: text });
}
