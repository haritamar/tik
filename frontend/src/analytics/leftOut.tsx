import { Trans, useTranslation } from "react-i18next";

import type { AccountOut, SummaryOut } from "./queries";
import { NameList } from "./ValueNotice";

/** Why a value can't be worked out for want of an exchange rate, as the API says it. */
const NO_RATE: ReadonlySet<string> = new Set(["no_rate", "no_rate_at_all"]);

type Figures = Pick<SummaryOut, "left_out" | "problems">;

/**
 * What the total leaves out, by what would bring it back: the properties that only lack an
 * exchange rate (market data brings it, and Data has nothing to do for them), and how many other
 * accounts (their data isn't complete, which Data shows).
 */
export function splitLeftOut(
  { left_out, problems }: Figures,
  accounts: readonly AccountOut[],
): { noRate: AccountOut[]; others: number } {
  const unrated = new Set(
    problems.filter((p) => NO_RATE.has(p.code)).map((p) => String(p.params.account)),
  );
  const noRate = accounts.filter(
    (a) => a.account_kind === "property" && left_out.includes(a.id) && unrated.has(a.display_name),
  );
  return { noRate, others: left_out.length - noRate.length };
}

/** That the figures leave out these properties until their exchange rate arrives. */
export function NoRateText({ properties }: { properties: readonly AccountOut[] }) {
  const { t } = useTranslation();
  return (
    <span data-fb="property-no-rate">
      <Trans
        t={t}
        i18nKey="property.noRate"
        components={{
          names: <NameList items={properties.map((a) => ({ key: a.id, name: a.display_name }))} />,
        }}
      />
    </span>
  );
}
