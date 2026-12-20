import { Group, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatPercent } from "../../lib/format";
import { InfoButton } from "../InfoButton";
import { periodName } from "./periodName";
import { isSome, type Property, type PropertyFigures } from "./realEstateApi";

type Cash = NonNullable<PropertyFigures["cash_on_cash"]>;

/** What the latest year with a mortgage statement left its owner in cash, with its parts. */
export function CashOnCash({ property, cash }: { property: Property; cash: Cash }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (v: string) => formatMoney(v, property.currency, language);
  const short = cash.left.startsWith("-") && isSome(cash.left);
  const share =
    cash.own_money === null
      ? t("realEstate.cash.unknown")
      : cash.rate === null
        ? t("realEstate.cash.none")
        : t("realEstate.cash.share", {
            rate: formatPercent(cash.rate, language),
            own: money(cash.own_money),
          });
  return (
    <Stack gap={4} data-fb="cash-on-cash">
      <Group gap={4}>
        <Text component="h3" fz={16} fw={600} m={0}>
          {t("realEstate.cash.title", { year: periodName(cash, t) })}
        </Text>
        <InfoButton label={t("realEstate.cash.help")}>
          <Text fz={13}>{t("realEstate.cash.explain")}</Text>
        </InfoButton>
      </Group>
      <Text fz={14}>
        {t(short ? "realEstate.cash.short" : "realEstate.cash.left", {
          rent: money(cash.net_rent),
          paid: money(cash.paid),
          left: money(short ? cash.left.slice(1) : cash.left),
        })}{" "}
        {share}
      </Text>
    </Stack>
  );
}
