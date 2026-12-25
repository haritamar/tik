import { Anchor, Box, UnstyledButton } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useMe } from "../auth/useMe";
import { revealCard } from "../pages/dataPage/ui";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import { token } from "../theme/theme";
import { useConnections } from "./connectorApi";

// The way in to Settings' AI assistants card from the pages where an assistant helps.

/** The id of Settings' card about AI assistants. */
export const ASSISTANTS_ID = "assistants-card";

export const HINT_DISMISSED_KEY = "tik-assistant-hint-dismissed";

function storedDismissed(): boolean {
  try {
    return window.localStorage.getItem(HINT_DISMISSED_KEY) !== null;
  } catch {
    return false;
  }
}

/**
 * One line that says an assistant can do this page's work, for who may change the portfolio, while
 * no assistant of theirs is connected. Putting it away holds on this device, for every page.
 */
export function AssistantHint({ page }: { page: "data" | "realEstate" }) {
  const { t } = useTranslation();
  const client = useQueryClient();
  const [dismissed, setDismissed] = useState(storedDismissed);
  const offered = (useMe().data?.connector_address ?? null) !== null;
  const manager = usePortfolio().current?.role === "manage";
  const wanted = offered && manager && !dismissed;
  const connections = useConnections(wanted);
  if (!wanted || connections.data?.length !== 0) return null;
  return (
    <Box
      role="note"
      data-fb="assistant-hint"
      style={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        columnGap: 12,
        background: token("accent-soft"),
        color: token("accent-text"),
        borderRadius: 12,
        padding: "6px 14px",
        fontSize: 14,
      }}
    >
      <span style={{ flex: "1 1 240px" }}>{t(`connector.hint.${page}`)}</span>
      <Anchor
        href="#/settings"
        c="inherit"
        fz={14}
        fw={600}
        underline="always"
        style={{ minHeight: 44, display: "inline-flex", alignItems: "center" }}
        onClick={() => {
          revealCard(ASSISTANTS_ID, () => client.isFetching() === 0);
        }}
      >
        {t("connector.hint.open")}
      </Anchor>
      <UnstyledButton
        fz={14}
        style={{ minHeight: 44, padding: "0 4px" }}
        onClick={() => {
          try {
            window.localStorage.setItem(HINT_DISMISSED_KEY, "1");
          } catch {
            // Storage blocked: it stays away until the page is opened again.
          }
          setDismissed(true);
        }}
      >
        {t("connector.hint.dismiss")}
      </UnstyledButton>
    </Box>
  );
}
