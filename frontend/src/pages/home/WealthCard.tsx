import { Group, Stack, Text } from "@mantine/core";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import { yearsBefore } from "../../analytics/dates";
import { EstimatedFoot } from "../../analytics/EstimatedFoot";
import { ChartEstimatedNote, latestExactFrom } from "../../analytics/EstimatedHistory";
import {
  DEFAULT_LENS,
  type Lens,
  type Scope,
  type SeriesOut,
  useValueSeries,
} from "../../analytics/queries";
import { daysBetween, type DayWindow, freqForDays, windowFromParams } from "../../analytics/range";
import { ValueChart } from "../../analytics/ValueChart";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import { useSearchParams } from "../../lib/useSearchParams";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, EmptyState, ErrorState } from "../common";
import { distinctNotes, NoteText } from "../dataPage/Notice";
import {
  asChoice,
  effectiveChoice,
  EXACT,
  RANGE_KEYS,
  RANGE_YEARS,
  type RangeChoice,
  RangeInputs,
  type RangeKeys,
  RangePresets,
} from "../RangeControl";

/**
 * Why the chart starts later than the return beside it. The return needs a value only at its two
 * ends, the chart one on every day, so a security with no price in between cuts the chart alone.
 * Nothing when both cover the same days.
 */
function ShorterThanReturn({
  series,
  since,
  estimated,
}: {
  series: SeriesOut;
  since: string;
  estimated: boolean;
}) {
  const { t } = useTranslation();
  if (series.since === null || series.since <= since) return null;
  const reasons = distinctNotes(series.problems.filter((p) => p.code.startsWith("history_from")));
  return (
    <Stack gap={2} data-fb="chart-shorter">
      <Text fz={13} c={token("muted")}>
        {t(estimated ? "home.chartShorterEstimated" : "home.chartShorter", {
          since: formatDate(since),
          from: formatDate(series.since),
        })}
      </Text>
      {reasons.map((p) => (
        <Text key={`${p.code}:${JSON.stringify(p.params)}`} fz={13} c={token("muted")}>
          <NoteText note={p} />
        </Text>
      ))}
    </Stack>
  );
}

/**
 * Value against net deposits over time, with the range controls (1Y/3Y/5Y/All, custom dates,
 * drag to zoom, reset). The range lives in the URL's `range`, `from` and `to`, next to any
 * other params the page keeps. Home's wealth chart, and Returns' growth chart with its own
 * lens, scope and wording.
 */
export function WealthCard({
  end,
  lens = DEFAULT_LENS,
  scope = {},
  titleId = "home-over-time",
  title,
  chartLabel,
  keys = RANGE_KEYS,
  returnSince,
}: {
  end: string;
  lens?: Lens;
  scope?: Scope;
  /** The card's heading id (the card is labelled by it). */
  titleId?: string;
  title?: string;
  chartLabel?: string;
  /** The URL params that hold the range: a page with its own params keeps them apart. */
  keys?: RangeKeys;
  /** The day the return shown beside the chart counts from, and whether its first days are
   * estimated from statements: the card says why when the chart can't reach as far back. */
  returnSince?: { since: string; estimated: boolean };
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  // The range lives in the URL (?range=3y, or ?range=3y&from=…&to=… once zoomed or custom), so
  // reload and back/forward keep it.
  const [params, setParams] = useSearchParams();
  const choice = asChoice(params.get(keys.range));

  // The whole history by month: where the data starts, and the chart itself for "All" when it
  // is long enough to stay monthly. For "All" the chart's query below has the same key (no
  // start, no end, month), so its loading, error and retry are this query's: the chart's own
  // query stays disabled until `first` is known, and shows this one's state meanwhile.
  const whole = useValueSeries(null, lens, scope);
  const first = whole.data?.points[0]?.day ?? null;
  const min = first === null ? null : `${first.slice(0, 8)}01`;
  // "Exact data only" starts at the latest day the scope's accounts are exact from. The day
  // comes from the whole history (the chart from that day on has nothing estimated left), and
  // without one the choice is "All".
  const exactStart = latestExactFrom(whole.data?.estimated_history ?? []);
  const preset = effectiveChoice(choice, exactStart);
  const years = preset === EXACT ? null : RANGE_YEARS[preset];

  const win = windowFromParams(params.get(keys.from), params.get(keys.to), min, end);
  const presetStart =
    preset === EXACT ? exactStart : years === null ? null : yearsBefore(end, years);
  const from = win?.from ?? presetStart ?? min;
  const days = from === null ? null : daysBetween(from, win?.to ?? end);
  const freq = days === null ? null : freqForDays(days);
  const series = useValueSeries(
    win?.from ?? (freq === "day" ? from : presetStart),
    lens,
    scope,
    null,
    {
      end: win?.to ?? null,
      freq: freq ?? "month",
      enabled: freq !== null,
      keepPrevious: true,
    },
  );
  const last = series.data?.points.at(-1);
  const pending = series.isPending;
  // The chart stays up while the next range loads, dimmed.
  const loading = series.isPlaceholderData;

  const update = (change: (next: URLSearchParams) => void, replace = false) => {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        change(next);
        return next;
      },
      { replace },
    );
  };
  const choose = (picked: RangeChoice) => {
    if (picked === "custom") {
      if (from === null) return;
      update((p) => {
        p.set(keys.range, choice);
        p.set(keys.from, from);
        p.set(keys.to, end);
      });
      return;
    }
    update((p) => {
      p.set(keys.range, picked);
      p.delete(keys.from);
      p.delete(keys.to);
    });
  };
  const setWindow = (next: DayWindow, replace = false) => {
    update((p) => {
      p.set(keys.range, choice);
      p.set(keys.from, next.from);
      p.set(keys.to, next.to);
    }, replace);
  };
  const reset = () => {
    update((p) => {
      p.set(keys.range, choice);
      p.delete(keys.from);
      p.delete(keys.to);
    });
  };

  // Escape resets a zoom, when it comes from inside this card (not from closing another
  // overlay, which also uses Escape) and isn't typed into a field. To make that reachable, a
  // zoom gesture moves focus to the card itself unless focus is already inside it.
  const cardId = `${titleId}-card`;
  const focusCard = () => {
    const card = document.getElementById(cardId);
    if (card && !card.contains(document.activeElement)) card.focus({ preventScroll: true });
  };
  const zoomed = win !== null;
  useEffect(() => {
    if (!zoomed) return;
    const onKey = (e: KeyboardEvent) => {
      const target = e.target;
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) return;
      if (!(target instanceof Element) || !target.closest(`[aria-labelledby='${titleId}']`)) return;
      reset();
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
    };
  });

  return (
    <Card fb="wealth-chart" padding="24px 28px" aria-labelledby={titleId} id={cardId} tabIndex={-1}>
      <Group justify="space-between" align="center" gap={12}>
        <Stack gap={4}>
          <CardTitle id={titleId}>{title ?? t("home.overTime")}</CardTitle>
          {last && series.data && (
            <Text
              fz={14}
              c={token("muted")}
              aria-busy={loading}
              style={{ opacity: loading ? 0.55 : 1, transition: "opacity 150ms" }}
            >
              {t("home.overTimeSummary", {
                contrib: formatMoney(last.contributions, series.data.currency, language, {
                  compact: true,
                }),
                gain: formatMoney(last.gain, series.data.currency, language, {
                  compact: true,
                  signed: true,
                }),
              })}
            </Text>
          )}
        </Stack>
        <Group gap={8} align="center" wrap="wrap">
          {zoomed && (
            <button
              type="button"
              onClick={reset}
              style={{
                font: "inherit",
                fontSize: 14,
                border: "none",
                cursor: "pointer",
                minHeight: 44,
                padding: "0 14px",
                borderRadius: 999,
                background: token("accent-soft"),
                color: token("accent-text"),
              }}
            >
              {t("home.resetZoom")}
            </button>
          )}
          <RangePresets
            value={zoomed ? "custom" : preset}
            customDisabled={from === null}
            exact={exactStart !== null}
            onChange={choose}
          />
        </Group>
      </Group>
      {win && (
        <RangeInputs
          window={win}
          min={min}
          max={end}
          onChange={(next) => {
            setWindow(next, true);
          }}
        />
      )}
      {pending ? (
        <CardSkeleton lines={4} />
      ) : series.isError ? (
        <ErrorState retry={() => void series.refetch()} />
      ) : series.data.points.length < 2 ? (
        <EmptyState>{t("home.seriesEmpty")}</EmptyState>
      ) : (
        <div
          aria-busy={loading}
          style={{ opacity: loading ? 0.55 : 1, transition: "opacity 150ms" }}
        >
          <ValueChart
            series={series.data}
            label={chartLabel ?? t("home.chartLabel")}
            freq={series.data.freq}
            onZoom={(a, b) => {
              setWindow({ from: a, to: b });
              focusCard();
            }}
            onResetZoom={zoomed ? reset : undefined}
          />
          <Text fz={13} c={token("muted")}>
            {t("home.dragHint")}
          </Text>
          <Approximate entries={series.data.approximate} />
          <EstimatedFoot estimates={series.data.estimates} />
          <ChartEstimatedNote series={series.data} />
          {returnSince && from !== null && min !== null && from <= min && whole.data && (
            <ShorterThanReturn series={whole.data} {...returnSince} />
          )}
        </div>
      )}
    </Card>
  );
}
