import { useTranslation } from "react-i18next";

import { Legend } from "../charts/ChartTooltip";
import { plotValue } from "../charts/scale";
import { TimeChart, type TimePoint, type TimeSeriesDef } from "../charts/TimeChart";
import { directionOf } from "../i18n";
import { useLanguage } from "../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../lib/format";
import { token } from "../theme/theme";
import { isSunday, monthTick, pointTitle } from "./dates";
import type { SeriesOut } from "./queries";
import type { SeriesFreq } from "./range";

type Point = SeriesOut["points"][number];

/** What one point stands for: a month (the default), a week or a day. */
export interface Resolution {
  freq: SeriesFreq;
  /** "Week ending 02/03/2025", for a week's point. */
  weekEnding: (date: string) => string;
}

function titleOf(day: string, language: "he" | "en", resolution: Resolution): string {
  if (resolution.freq === "day") return formatDate(day);
  if (resolution.freq === "week")
    // The period's last day isn't always a week's end; it is then just that day.
    return isSunday(day) ? resolution.weekEnding(formatDate(day)) : formatDate(day);
  return pointTitle(day, language);
}

/** The chart's points: value and net deposits, with the gain in the tooltip. */
export function valuePoints(
  points: readonly Point[],
  currency: string,
  language: "he" | "en",
  gainLabel: string,
  resolution?: Resolution,
): TimePoint[] {
  const by: Resolution = resolution ?? { freq: "month", weekEnding: formatDate };
  return points.map((p) => ({
    key: p.day,
    title: titleOf(p.day, language, by),
    tick: by.freq === "month" ? monthTick(p.day) : formatDate(p.day),
    values: { value: plotValue(p.value), contributions: plotValue(p.contributions) },
    display: {
      value: formatMoney(p.value, currency, language),
      contributions: formatMoney(p.contributions, currency, language),
    },
    extra: [
      {
        key: "gain",
        label: gainLabel,
        value: formatMoney(p.gain, currency, language, { signed: true }),
        valueColor: p.gain.startsWith("-") ? token("loss") : token("gain"),
        strong: true,
        separated: true,
      },
    ],
  }));
}

/** Value against net deposits over time, with a legend. */
export function ValueChart({
  series,
  label,
  height = 260,
  freq = "month",
  onZoom,
  onResetZoom,
}: {
  series: SeriesOut;
  label: string;
  height?: number;
  /** What a point stands for (the series' own frequency). */
  freq?: SeriesFreq;
  onZoom?: ((from: string, to: string) => void) | undefined;
  onResetZoom?: (() => void) | undefined;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const defs: TimeSeriesDef[] = [
    { key: "value", label: t("home.value"), color: token("accent"), kind: "area" },
    {
      key: "contributions",
      label: t("home.contrib"),
      color: token("chart-contrib"),
      kind: "dashed",
    },
  ];
  return (
    <>
      <TimeChart
        series={defs}
        points={valuePoints(series.points, series.currency, language, t("home.gainLabel"), {
          freq,
          weekEnding: (date) => t("home.weekEnding", { date }),
        })}
        label={label}
        height={height}
        onZoom={onZoom}
        onResetZoom={onResetZoom}
        dir={directionOf(language)}
        formatAxis={(v) => formatMoney(String(v), series.currency, language, { compact: true })}
      />
      <Legend
        items={defs.map((d) => ({
          key: d.key,
          label: d.label,
          color: d.color,
          kind: d.kind === "dashed" ? "dashed" : "line",
        }))}
      />
    </>
  );
}
