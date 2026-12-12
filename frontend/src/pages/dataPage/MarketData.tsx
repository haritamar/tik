import { Box, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import type { components } from "../../api/schema";
import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { jobActive, usePortfolioScope, useRefreshMarketData } from "./dataApi";
import { RefreshDetails } from "./RefreshDetails";
import { ActionButton, errorCode, Note, Panel, SectionTitle } from "./ui";

type Job = components["schemas"]["JobOut"];

// Market data: when prices, exchange rates and CPI were last refreshed, and a button to refresh
// them now. tik also refreshes at start (at most daily); this is for "now".

/** DD/MM/YYYY, HH:MM in both languages, in the portfolio's own time zone. */
function formatWhen(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${String(d.getFullYear())}, ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const HEADLINES = new Set(["partial", "failed", "broke", "interrupted"]);

/** How a finished refresh with problems ended, in words (never the server's English text): a
 * refresh where only some sources failed says so and that the rest were updated. */
function Headline({ job }: { job: Job }) {
  const { t } = useTranslation();
  const kind = (job.error_code ?? "").replace(/^refresh_/, "");
  const known = HEADLINES.has(kind) ? kind : "unknown";
  return (
    <Note tone={known === "partial" ? "warn" : "loss"} role="alert">
      <Text fz={14}>{t(`data.refresh.headline.${known}`)}</Text>
    </Note>
  );
}

export function MarketDataSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin(); // a refresh is the operator's: the API refuses anyone else
  const refresh = useRefreshMarketData();
  const job = refresh.job ?? refresh.last;
  const active = refresh.running || jobActive(job ?? undefined);
  const when = job ? (job.finished_at ?? job.started_at ?? job.created_at) : null;
  const results = job?.results ?? [];
  const failed = !active && job?.status === "failed" ? job : null;
  const startError = refresh.startError;

  return (
    <Panel labelledBy="market-title" fb="market-data">
      <SectionTitle
        id="market-title"
        title={t("data.refresh.title")}
        note={t("data.refresh.note")}
      />
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 12 }}>
        {canManage && !notAdmin && (
          <ActionButton
            primary
            loading={active}
            onClick={refresh.start}
            aria-describedby="market-last"
          >
            {active ? t("data.refresh.running") : t("data.refresh.button")}
          </ActionButton>
        )}
        <Text id="market-last" fz={14} c={token("muted")} role="status">
          {active
            ? t("data.refresh.active")
            : when
              ? `${t("data.refresh.last", { when: formatWhen(when) })} · ${t(
                  `data.refresh.${job?.status === "succeeded" ? "succeeded" : "failed"}`,
                )}`
              : t("data.refresh.never")}
        </Text>
      </Box>
      {startError !== null && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(startError)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
      {failed && <Headline job={failed} />}
      {!active && results.length > 0 && <RefreshDetails results={results} />}
    </Panel>
  );
}
