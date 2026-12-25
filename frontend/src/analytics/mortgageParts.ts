import type { TFunction } from "i18next";

import { subtractDecimals } from "../lib/decimal";
import { formatDate } from "../lib/format";
import type { PropertyEstimate } from "./PropertyNotes";

const NONZERO = /[1-9]/;

/** The sentences about a property's mortgage: nothing for a property without one. The API says
 * what is owed, from when its figures count and which years are missing; nothing is worked out. */
export function mortgageParts(
  p: PropertyEstimate,
  returns: boolean,
  money: (v: string) => string,
  t: TFunction,
  /** False where what is owed and the equity are shown as figures of their own. */
  figures = true,
): string[] {
  const out: string[] = [];
  if (p.before_mortgage) out.push(t("property.beforeMortgage"));
  if (p.mortgage_as_of !== null && p.owed !== null && p.equity !== null) {
    if (figures)
      out.push(
        t("property.owed", {
          // The mortgage's part: what is still to pay the seller is said on its own.
          owed: money(subtractDecimals(p.owed, p.owed_to_seller) ?? p.owed),
          day: formatDate(p.mortgage_as_of),
          equity: money(p.equity),
        }),
      );
    // A rate needs money of the owner's own in it: with none, or less than none, there is no
    // return to show. A home they live in has none anyway.
    if (returns && !p.lived_in && (p.equity.startsWith("-") || !NONZERO.test(p.equity)))
      out.push(t(p.equity.startsWith("-") ? "property.noRateNegative" : "property.noRateFinanced"));
  }
  if (p.mortgage_prepared) out.push(t("property.mortgagePrepared"));
  if (p.mortgage_known_from !== null)
    out.push(t("property.mortgageFrom", { day: formatDate(p.mortgage_known_from) }));
  if (p.mortgage_missing_years.length > 0)
    out.push(
      t("property.mortgageMissingYears", {
        count: p.mortgage_missing_years.length,
        years: p.mortgage_missing_years.join(", "),
      }),
    );
  return out;
}
