import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { formatDate } from "../lib/format";
import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import { type Scope, type SeriesOut, type SummaryOut, useAccounts } from "./queries";

/** An account with history from before its transactions, estimated from its monthly statements. */
export type EstimatedHistory = SummaryOut["estimated_history"][number];

/** The latest day from which the data is exact across these accounts (null when none). */
export function latestExactFrom(history: readonly EstimatedHistory[]): string | null {
  return history.reduce<string | null>(
    (latest, h) => (latest === null || h.exact_from > latest ? h.exact_from : latest),
    null,
  );
}

/** The estimated history of the accounts a scope shows (a group is already filtered by the API). */
export function inScope(history: readonly EstimatedHistory[], scope: Scope): EstimatedHistory[] {
  return history.filter((h) => scope.account_id === undefined || h.account_id === scope.account_id);
}

/**
 * A short mark on a figure that includes estimated days: "estimated", and from which day the
 * data is exact. Nothing when the figure is exact.
 */
export function EstimatedMark({ exactFrom }: { exactFrom: string | null | undefined }) {
  const { t } = useTranslation();
  if (!exactFrom) return null;
  return (
    <span
      data-fb="estimated-mark"
      title={t("analytics.estimatedHistory.markTitle", { date: formatDate(exactFrom) })}
      style={{
        fontSize: 11,
        fontWeight: 400,
        lineHeight: 1.2,
        color: token("warn"),
        whiteSpace: "nowrap",
      }}
    >
      {t("analytics.estimatedHistory.mark")}
    </span>
  );
}

/**
 * The explanation, once per page: which accounts have history estimated from monthly statements,
 * from when to when, and what that does to the returns. Nothing when nothing is estimated.
 */
export function EstimatedNote({ history }: { history: readonly EstimatedHistory[] }) {
  const { t } = useTranslation();
  const accounts = useAccounts();
  const latest = latestExactFrom(history);
  if (latest === null) return null;
  const names = new Map((accounts.data ?? []).map((a) => [a.id, a.display_name]));
  return (
    <Stack gap={2} data-fb="estimated-history">
      {history.map((h) => (
        <Text key={h.account_id} fz={13} c={token("muted")}>
          <Isolated>
            {t("analytics.estimatedHistory.account", {
              account: names.get(h.account_id) ?? String(h.account_id),
              start: formatDate(h.start),
              exact: formatDate(h.exact_from),
            })}
          </Isolated>
        </Text>
      ))}
      <Text fz={13} c={token("muted")}>
        {t("analytics.estimatedHistory.foot", { date: formatDate(latest) })}
      </Text>
    </Stack>
  );
}

/** The explanation under a chart that starts before the day its accounts are exact from. */
export function ChartEstimatedNote({ series }: { series: SeriesOut }) {
  const exact = latestExactFrom(series.estimated_history);
  const first = series.points[0]?.day;
  if (exact === null || first === undefined || first >= exact) return null;
  return <EstimatedNote history={series.estimated_history} />;
}
