import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import type { components } from "../api/schema";
import { useLanguage } from "../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../lib/format";
import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import { mortgageParts } from "./mortgageParts";
import { useAccounts } from "./queries";

export type PropertyEstimate = components["schemas"]["PropertyEstimateOut"];

/**
 * What the value of each property in the figures rests on: the index that carried it and how old
 * its newest figure is, the last value the user entered, and a range. A property's value is
 * always an estimate, so every card that counts one says this. Nothing when there is none.
 */
export function PropertyNotes({
  properties,
  returns = false,
}: {
  properties: readonly PropertyEstimate[];
  /** On the returns page: say why a home with nothing of its owner's in it has no rate. */
  returns?: boolean;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const accounts = useAccounts();
  if (properties.length === 0) return null;
  const names = new Map((accounts.data ?? []).map((a) => [a.id, a.display_name]));
  const money = (p: PropertyEstimate, v: string) => formatMoney(v, p.currency, language);
  return (
    <Stack gap={4} data-fb="property-notes">
      <Text fz={13} fw={600}>
        {t("property.title")}
      </Text>
      <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {properties.map((p) => {
          const day = p.checked_month_only ? formatMonth(p.checked_day) : formatDate(p.checked_day);
          const parts = [
            t(`property.basis.${p.basis}`, { month: p.index_day ? formatMonth(p.index_day) : "" }),
            t("property.checked", { kind: t(`property.kinds.${p.checked_kind}`), day }),
            t("property.range", { low: money(p, p.low), high: money(p, p.high) }),
            ...(p.has_purchase
              ? []
              : [t(p.lived_in ? "property.noPurchaseLivedIn" : "property.noPurchase")]),
            ...(p.lived_in ? [t("property.livedIn")] : []),
            ...mortgageParts(p, returns, (v) => money(p, v), t),
          ];
          const name = names.get(p.account_id); // not known yet, or the accounts failed to load
          return (
            <li key={p.account_id} style={{ fontSize: 13, color: token("muted") }}>
              {name !== undefined && (
                <>
                  <Isolated>{name}</Isolated>:{" "}
                </>
              )}
              {parts.join(" ")}
            </li>
          );
        })}
      </ul>
    </Stack>
  );
}
