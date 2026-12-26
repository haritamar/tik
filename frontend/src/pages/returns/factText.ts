import { useTranslation } from "react-i18next";

import type { components } from "../../api/schema";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatNumber } from "../../lib/format";

type Schemas = components["schemas"];
type PriceUnit = Schemas["PriceUnit"];
export type Fact = Schemas["FactOut"];
export type FactField = Schemas["SuggestionField"];

/** How a price reads in its unit: "10,125 agorot", "₪101.25", "$12.50". */
export function usePriceText() {
  const { t } = useTranslation();
  const { language } = useLanguage();
  return (close: string, unit: PriceUnit, currency: string) => {
    if (unit !== "agorot") return formatMoney(close, currency, language, { amount: "single" });
    const price = formatNumber(close, language, Math.min(close.split(".")[1]?.length ?? 0, 4));
    return currency === "ILS"
      ? t("security.priceAgorot", { price })
      : t("security.priceHundredths", { price, currency });
  };
}

/** A choice of one of the fields picked from a list, such as "Bonds". */
export function useChoiceText() {
  const { t } = useTranslation();
  return (field: FactField, code: string): string => {
    if (field === "asset_class") {
      if (code === "guaranteed_bonds") return t("suggestions.guaranteedBonds");
      if (code === "mixed") return t("suggestions.mixed");
      return t(`classification.class.${code}`, { defaultValue: code });
    }
    if (field === "kind") return t(`security.kinds.${code}`, { defaultValue: code });
    if (field === "no_ticker") return t("suggestions.noTicker");
    if (field === "region" || field === "style")
      return t(`classification.${field}.${code}`, { defaultValue: code });
    return code;
  };
}

/** A shared fact's value in words: "₪12.50 on 03/02/2025", "0.5%", "Bonds". */
export function useFactText() {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const priceText = usePriceText();
  const choice = useChoiceText();
  return (field: FactField, fact: Fact): string => {
    const date = fact.day ? formatDate(fact.day) : "";
    switch (field) {
      case "price":
        return t("security.latestValue", {
          price: priceText(fact.value, fact.unit ?? "major", fact.currency ?? ""),
          date,
        });
      case "split":
        return t("security.splitRow", { date, ratio: fact.value });
      case "fee":
      case "equity":
      case "fx":
      case "bonds":
        return `${formatNumber(fact.value, language, fact.value.split(".")[1]?.length ?? 0)}%`;
      default:
        return choice(field, fact.value);
    }
  };
}
