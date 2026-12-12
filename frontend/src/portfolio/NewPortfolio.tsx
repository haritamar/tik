import { Stack, TextInput } from "@mantine/core";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { api, unwrap } from "../api/client";
import { PORTFOLIOS_KEY } from "../api/keys";
import type { components } from "../api/schema";
import { useLanguage } from "../i18n/LanguageProvider";
import { ActionButton, errorCode, Note } from "../pages/dataPage/ui";
import { type Portfolio, usePortfolio } from "./PortfolioProvider";

/**
 * Creates a portfolio and switches to it once the list of portfolios holds it. The switch is
 * here, not in a caller's callback, so it happens even if the form closed while it waited.
 */
export function useCreatePortfolio() {
  const client = useQueryClient();
  const { choose } = usePortfolio();
  return useMutation({
    mutationFn: async (body: components["schemas"]["PortfolioIn"]) =>
      unwrap(await api.POST("/api/portfolios", { body })),
    onSuccess: async (portfolio) => {
      await client.invalidateQueries({ queryKey: PORTFOLIOS_KEY });
      choose(portfolio.id);
    },
  });
}

/** Names a new portfolio, creates it and shows it (the Data page's first step, and the header's menu). */
export function NewPortfolioForm({ onCreated }: { onCreated?: (portfolio: Portfolio) => void }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const create = useCreatePortfolio();
  const [name, setName] = useState("");
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        if (!name.trim()) return;
        create.mutate(
          { name: name.trim(), locale: language },
          {
            onSuccess: (portfolio) => {
              onCreated?.(portfolio);
            },
          },
        );
      }}
    >
      <Stack gap={10} maw={420}>
        <TextInput
          label={t("data.newPortfolio.name")}
          value={name}
          onChange={(e) => {
            setName(e.currentTarget.value);
          }}
          size="md"
          data-autofocus
        />
        <ActionButton
          primary
          type="submit"
          disabled={!name.trim()}
          loading={create.isPending}
          style={{ alignSelf: "flex-start" }}
        >
          {t("data.newPortfolio.create")}
        </ActionButton>
        {create.isError && (
          <Note tone="loss" role="alert">
            {t(`data.errors.${errorCode(create.error)}`, {
              defaultValue: t("data.errors.unknown"),
            })}
          </Note>
        )}
      </Stack>
    </form>
  );
}
