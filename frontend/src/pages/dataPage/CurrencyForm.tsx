import { NativeSelect, Stack } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { useAnswerCurrency, useSetCurrency } from "./dataApi";
import { ActionButton, errorCode, Note } from "./ui";

/** The currencies tik handles (tik.importers.manual.CURRENCIES). */
export const CURRENCIES = ["USD", "EUR", "GBP", "CHF", "JPY", "CAD", "AUD", "ILS"] as const;

/** Pick the currency a security is traded in, and save it. */
export function CurrencyForm({
  securityId,
  initial = "",
  question = false,
  onSaved,
}: {
  securityId: number;
  /** The currency picked so far (a pick being corrected). */
  initial?: string;
  /** Answers Data's question, which may be about a security of another portfolio. */
  question?: boolean;
  onSaved?: (currency: string) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const edit = useSetCurrency(securityId);
  const answer = useAnswerCurrency(securityId, initial || null);
  const save = question ? answer : edit;
  const [currency, setCurrency] = useState(initial);
  const names = new Intl.DisplayNames([language], { type: "currency" });
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        if (!currency) return;
        save.mutate(currency, {
          onSuccess: () => {
            onSaved?.(currency);
          },
        });
      }}
    >
      <Stack gap={8} align="flex-start">
        <NativeSelect
          label={t("security.currencyLabel")}
          value={currency}
          onChange={(e) => {
            setCurrency(e.currentTarget.value);
            save.reset();
          }}
          data={[
            { value: "", label: t("security.currencyChoose") },
            ...CURRENCIES.map((code) => ({
              value: code,
              label: `${names.of(code) ?? code} (${code})`,
            })),
          ]}
          styles={{ input: { minHeight: 44, borderRadius: 12 } }}
        />
        <ActionButton
          primary
          type="submit"
          loading={save.isPending}
          disabled={!currency || currency === initial}
        >
          {t("security.currencySave")}
        </ActionButton>
        {save.isError && (
          <Note tone="loss" role="alert">
            {t(`security.errors.${errorCode(save.error)}`, {
              defaultValue: t(`data.errors.${errorCode(save.error)}`, {
                defaultValue: t("data.errors.unknown"),
              }),
            })}
          </Note>
        )}
      </Stack>
    </form>
  );
}
