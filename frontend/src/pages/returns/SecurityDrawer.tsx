import { Drawer, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import { ChartEstimatedNote, EstimatedMark, EstimatedNote } from "../../analytics/EstimatedHistory";
import {
  type Lens,
  type SeriesOut,
  useAllocation,
  useSecurityReturns,
  useSecurityTrades,
  useSecurityYears,
  useValueSeries,
} from "../../analytics/queries";
import { formatRate, rateColor } from "../../analytics/rates";
import { valuePoints } from "../../analytics/ValueChart";
import { Legend, type TooltipRow } from "../../charts/ChartTooltip";
import { TimeChart, type TimePoint } from "../../charts/TimeChart";
import { directionOf } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatPrice, formatUnits } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { CardSkeleton, CardTitle, EmptyState, ErrorState } from "../common";
import { RiskFigures } from "./Risk";
import { SecurityEdits } from "./SecurityEdits";
import { measure, yearLabel } from "./shape";

export interface Trade {
  value_date: string;
  type: string;
}

/** Each trade on the first point at or after its day: buys up, sells down, counted in the tooltip. */
export function withTrades(
  points: TimePoint[],
  days: readonly string[],
  trades: readonly Trade[],
  labels: {
    buys: (n: number) => string;
    sells: (n: number) => string;
    bought: string;
    sold: string;
  },
): TimePoint[] {
  const buys = new Map<number, number>();
  const sells = new Map<number, number>();
  for (const trade of trades) {
    const i = days.findIndex((d) => d >= trade.value_date);
    if (i < 0) continue;
    const counts = trade.type === "SELL" ? sells : buys;
    counts.set(i, (counts.get(i) ?? 0) + 1);
  }
  return points.map((p, i) => {
    const marks: NonNullable<TimePoint["marks"]> = [];
    const extra: TooltipRow[] = [...(p.extra ?? [])];
    const bought = buys.get(i);
    const sold = sells.get(i);
    if (bought) {
      marks.push({ key: "buy", color: token("series-3"), direction: "up" });
      extra.push({
        key: "buys",
        label: labels.bought,
        value: labels.buys(bought),
        separated: true,
      });
    }
    if (sold) {
      marks.push({ key: "sell", color: token("series-4"), direction: "down" });
      extra.push({
        key: "sells",
        label: labels.sold,
        value: labels.sells(sold),
        separated: !bought,
      });
    }
    return marks.length ? { ...p, marks, extra } : p;
  });
}

function ValueWithTrades({
  series,
  securityId,
  accountId,
}: {
  series: SeriesOut;
  securityId: number;
  accountId: number;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const trades = useSecurityTrades(securityId, accountId);
  const base = valuePoints(series.points, series.currency, language, t("home.gainLabel"));
  const points = withTrades(
    base,
    series.points.map((p) => p.day),
    trades.data?.items ?? [],
    {
      buys: (count) => t("returns.drawer.buys", { count }),
      sells: (count) => t("returns.drawer.sells", { count }),
      bought: t("returns.drawer.bought"),
      sold: t("returns.drawer.sold"),
    },
  );
  return (
    <>
      <TimeChart
        series={[
          { key: "value", label: t("home.value"), color: token("accent"), kind: "area" },
          {
            key: "contributions",
            label: t("home.contrib"),
            color: token("chart-contrib"),
            kind: "dashed",
          },
        ]}
        points={points}
        height={200}
        label={t("returns.drawer.value")}
        dir={directionOf(language)}
        formatAxis={(v) => formatMoney(String(v), series.currency, language, { compact: true })}
      />
      <Legend
        items={[
          { key: "value", label: t("home.value"), color: token("accent"), kind: "line" },
          {
            key: "contributions",
            label: t("home.contrib"),
            color: token("chart-contrib"),
            kind: "dashed",
          },
          { key: "buy", label: t("returns.drawer.bought"), color: token("series-3"), kind: "bar" },
          { key: "sell", label: t("returns.drawer.sold"), color: token("series-4"), kind: "bar" },
        ]}
      />
    </>
  );
}

/** A security's value over time with its buys and sells, and its returns by year, inside one account. */
export function SecurityDrawer({
  security,
  lens,
  accountName,
  real = false,
  start = null,
  onClose,
}: {
  security: { id: number; name: string; accountId: number } | null;
  lens: Lens;
  accountName: string;
  /** The page's choices, which the risk figures follow as the security's row does. */
  real?: boolean;
  start?: string | null;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const id = security?.id ?? null;
  const scope = security ? { account_id: security.accountId } : {};
  // Closed, it stays mounted (focus returns to the link) but asks for nothing: with no account
  // the requests would be for the whole portfolio.
  const enabled = security !== null;
  const series = useValueSeries(null, lens, scope, id, { enabled });
  const years = useSecurityYears(id, lens, scope);
  // The request behind the security's row in the table, so both show the same figures.
  const period = useSecurityReturns(security?.accountId ?? null, lens, start);
  const row = period.data?.rows.find((r) => r.security_id === id);
  // The units held now in this account come with the account's allocation: no route of their own.
  const allocation = useAllocation(lens.currency, scope, { enabled });
  const held = allocation.data?.holdings.find(
    (h) => h.security_id === id && h.account_id === security?.accountId,
  );
  return (
    <Drawer
      data-fb="security-drawer"
      opened={security !== null}
      onClose={onClose}
      position="right"
      size="lg"
      title={<Isolated>{security?.name}</Isolated>}
      closeButtonProps={{ "aria-label": t("returns.drawer.close") }}
    >
      {security && (
        <Stack gap={20}>
          <Text fz={14} c={token("muted")}>
            {t("returns.drawer.inAccount", { account: accountName })} ·{" "}
            {t("returns.drawer.beforeFees")}
          </Text>
          {held?.quantity != null && held.price != null && (
            <Text fz={15}>
              {t("returns.drawer.held", {
                account: accountName,
                units: formatUnits(held.quantity, language),
                price: formatPrice(held.price, held.currency, language),
              })}
            </Text>
          )}
          <Stack gap={10} data-fb="value-chart">
            <CardTitle>{t("returns.drawer.value")}</CardTitle>
            {series.isPending ? (
              <CardSkeleton lines={3} />
            ) : series.isError ? (
              <ErrorState retry={() => void series.refetch()} />
            ) : series.data.points.length < 2 ? (
              <EmptyState>{t("home.seriesEmpty")}</EmptyState>
            ) : (
              <>
                <ValueWithTrades
                  series={series.data}
                  securityId={security.id}
                  accountId={security.accountId}
                />
                <Approximate entries={series.data.approximate} />
                <ChartEstimatedNote series={series.data} />
              </>
            )}
          </Stack>
          <Stack gap={10} data-fb="years-table">
            <CardTitle>{t("returns.drawer.years")}</CardTitle>
            {years.isPending ? (
              <CardSkeleton lines={3} />
            ) : years.isError ? (
              <ErrorState retry={() => void years.refetch()} />
            ) : (
              <table style={{ borderCollapse: "collapse", fontSize: 14, width: "100%" }}>
                <thead>
                  <tr style={{ color: token("muted"), fontSize: 13 }}>
                    <th scope="col" style={{ textAlign: "start", fontWeight: 500, padding: 6 }}>
                      {t("returns.drawer.colYear")}
                    </th>
                    <th scope="col" style={{ textAlign: "start", fontWeight: 500, padding: 6 }}>
                      XIRR
                    </th>
                    <th scope="col" style={{ textAlign: "start", fontWeight: 500, padding: 6 }}>
                      TWR
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {years.data.rows.map((row) => {
                    const mwr = measure(row, "mwr", false);
                    const twr = measure(row, "twr", false);
                    return (
                      <tr key={row.start} style={{ borderTop: `1px solid ${token("soft")}` }}>
                        <th scope="row" style={{ textAlign: "start", fontWeight: 400, padding: 6 }}>
                          {yearLabel(row, years.data.end, t)}{" "}
                          <EstimatedMark exactFrom={row.exact_from} />
                        </th>
                        <td style={{ padding: 6, color: rateColor(mwr) }}>
                          <Isolated>{formatRate(mwr, language)}</Isolated>
                        </td>
                        <td style={{ padding: 6, color: rateColor(twr) }}>
                          <Isolated>{formatRate(twr, language)}</Isolated>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {years.data && <EstimatedNote history={years.data.estimated_history} />}
          </Stack>
          {period.isPending && <CardSkeleton lines={2} />}
          {period.isError && <ErrorState retry={() => void period.refetch()} />}
          {row?.risk && (
            <div data-fb="risk">
              <RiskFigures row={row} real={real} currency={lens.currency} />
            </div>
          )}
          <SecurityEdits securityId={security.id} />
        </Stack>
      )}
    </Drawer>
  );
}
