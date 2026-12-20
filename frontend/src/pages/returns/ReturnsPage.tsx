import { Group, NativeSelect, Stack, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import { yearsBefore } from "../../analytics/dates";
import { EstimatedMark, inScope, latestExactFrom } from "../../analytics/EstimatedHistory";
import { PropertyNotes } from "../../analytics/PropertyNotes";
import {
  type Lens,
  type ReturnsOut,
  type Scope,
  useAccounts,
  useReturnsByYear,
  useSummary,
  type View,
} from "../../analytics/queries";
import { isIsoDay } from "../../analytics/range";
import { bestYear, formatRate, rateColor, type ReturnOut, yearOf } from "../../analytics/rates";
import { groupsIn, scopeOf } from "../../analytics/scopes";
import { ValueNotice } from "../../analytics/ValueNotice";
import { barAxis } from "../../charts/barAxis";
import { BarChart, type BarGroup, useMeasured } from "../../charts/BarChart";
import { Legend } from "../../charts/ChartTooltip";
import { directionOf } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { useSearchParams } from "../../lib/useSearchParams";
import { useSettled } from "../../lib/useSettled";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, EmptyState, ErrorState, Segmented } from "../common";
import { NoteText } from "../dataPage/Notice";
import { GroupHelp } from "../GroupHelp";
import { WealthCard } from "../home/WealthCard";
import { InfoButton } from "../InfoButton";
import { PageTitle, PortfolioGate } from "../Page";
import { Problems } from "../Problems";
import {
  asChoice,
  asRange,
  effectiveChoice,
  EXACT,
  RANGE_YEARS,
  type RangeChoice,
  RangeInputs,
  RangePresets,
  ResetZoom,
  useZoomCard,
} from "../RangeControl";
import { GROWTH_KEYS, PERIOD_KEYS, RETURNS_PARAMS, YEARS_KEYS } from "../routeParams";
import { todayIso } from "../transactions/filters";
import { RiskFigures } from "./Risk";
import { accountTable, lastYears, measure, scopeRows, spanFromParams, yearLabel } from "./shape";
import { TagTable } from "./TagTable";
import { YearTable } from "./YearTable";

const CURRENCIES = ["ILS", "USD"] as const;
const VIEWS: readonly View[] = ["net", "pre_tax", "gross_of_fees"];

function Kpi({
  label,
  value,
  color,
  note,
  caveat,
  dagger = false,
  exactFrom = null,
  help,
}: {
  label: string;
  value: string;
  color?: string;
  note: string;
  caveat?: string | undefined;
  dagger?: boolean;
  /** The figure includes estimated days; exact from this day. */
  exactFrom?: string | null | undefined;
  help?: ReactNode;
}) {
  return (
    <Card fb="kpi" style={{ flex: "1 1 220px", gap: 4 }} padding="20px 22px" component="div">
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={30} fw={700} c={color ?? token("text")}>
        <Isolated>{value}</Isolated>
        {dagger && (
          <span aria-hidden="true" style={{ fontSize: 16, color: token("warn") }}>
            †
          </span>
        )}
      </Text>
      <EstimatedMark exactFrom={exactFrom} />
      <Text fz={13} c={token("muted")}>
        {note}
      </Text>
      {caveat && (
        <Text fz={12} c={token("warn")}>
          {caveat}
        </Text>
      )}
      {help && <div style={{ marginInlineStart: -10, marginBlockEnd: -10 }}>{help}</div>}
    </Card>
  );
}

/** Keeps a number whole inside a sentence of the other direction. */
const isolate = (text: string) => `\u2068${text}\u2069`;

function Kpis({
  returns,
  real,
  currency,
}: {
  returns: ReturnsOut;
  real: boolean;
  currency: string;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const whole = scopeRows(returns.all_time)[0];
  if (!whole) return null;
  const held = accountTable(returns).some((a) => a.valuedTo !== null && a.estimate === null);
  const caveat = held ? t("returns.heldCaveat") : undefined;
  const since = formatDate(whole.start);
  // Both cards lead with the yearly rate (or the period's return under a year), the total
  // since the start beneath it (old#347).
  const note = (row: ReturnOut | null | undefined) => {
    if (!row?.annualized) return t("returns.since", { date: since });
    return row.cumulative == null
      ? t("returns.annualSince", { date: since })
      : t("returns.totalSince", { date: since, total: formatRate(row.cumulative, language) });
  };
  const xirr = measure(whole, "mwr", real);
  const twr = measure(whole, "twr", real);
  const twrRow = real ? whole.real_twr : whole.twr;
  const cumulative = twrRow?.cumulative ?? null;
  const best = bestYear(scopeRows(returns.rows), real);
  return (
    <Group gap={16} align="stretch" wrap="wrap" data-fb="kpis">
      <Kpi
        label={real ? t("analytics.xirrReal") : t("analytics.xirr")}
        value={formatRate(xirr, language)}
        color={rateColor(xirr)}
        note={note(real ? whole.real_mwr : whole.mwr)}
        caveat={caveat}
        dagger={held}
        exactFrom={whole.exact_from}
        help={
          <InfoButton label={t("returns.infoButton")}>
            <Text fz={14} lh={1.5} c={token("muted")}>
              {t("returns.xirrHelp")}
            </Text>
          </InfoButton>
        }
      />
      <Kpi
        label={real ? t("analytics.twrReal") : t("analytics.twr")}
        value={formatRate(twr, language)}
        color={rateColor(twr)}
        note={`${note(twrRow)} · ${t("analytics.twrHint")}`}
        caveat={caveat}
        dagger={held}
        exactFrom={whole.exact_from}
        help={
          cumulative === null ? undefined : (
            <InfoButton label={t("returns.infoButton")}>
              <Text fz={14} lh={1.5} c={token("muted")}>
                {t(real ? "returns.twrHelpReal" : "returns.twrHelp", {
                  one: formatMoney("1", currency, language),
                  date: isolate(since),
                  worth: isolate(
                    formatMoney((1 + cumulative).toFixed(6), currency, language, {
                      amount: "single",
                    }),
                  ),
                })}
                {!real && currency === "ILS" && whole.inflation !== null
                  ? ` ${t("returns.twrHelpInflation", {
                      inflation: isolate(formatPercent(whole.inflation, language)),
                    })}`
                  : ""}
              </Text>
            </InfoButton>
          )
        }
      />
      <Kpi
        label={real ? t("returns.bestReal") : t("returns.best")}
        value={best ? formatRate(best.rate, language) : "—"}
        color={rateColor(best?.rate)}
        note={best ? String(best.year) : t("returns.noBest")}
      />
      <Kpi
        label={t("returns.cumInflation")}
        value={whole.inflation === null ? "—" : formatPercent(whole.inflation, language)}
        note={t("returns.inflationSince", { date: since })}
      />
    </Group>
  );
}

/**
 * The years the by-year chart shows: a preset (the last 1, 3 or 5 calendar years, or all of them)
 * or a range dragged on the chart, kept in the URL (`years`, `yearsFrom`, `yearsTo`) apart from
 * the page's period.
 */
function useYears(all: readonly number[]) {
  const [params, setParams] = useSearchParams();
  const preset = asRange(params.get(YEARS_KEYS.range));
  const zoom = spanFromParams(params.get(YEARS_KEYS.from), params.get(YEARS_KEYS.to), all);
  const choose = (choice: RangeChoice, from?: string, to?: string) => {
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      next.set(YEARS_KEYS.range, choice);
      next.delete(YEARS_KEYS.from);
      next.delete(YEARS_KEYS.to);
      if (from !== undefined && to !== undefined) {
        next.set(YEARS_KEYS.from, from);
        next.set(YEARS_KEYS.to, to);
      }
      return next;
    });
  };
  return {
    preset,
    zoomed: zoom !== null,
    span: zoom ?? lastYears(all, RANGE_YEARS[preset]),
    choose,
    zoom: (from: string, to: string) => {
      choose(preset, from, to);
    },
    reset: () => {
      choose(preset);
    },
  };
}

function AnnualBars({ returns, real }: { returns: ReturnsOut; real: boolean }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const rows = [...scopeRows(returns.rows)].sort((a, b) => yearOf(a) - yearOf(b));
  const series = [
    { key: "mwr", label: t("analytics.xirr"), color: token("xirr") },
    { key: "twr", label: t("analytics.twr"), color: token("xirr"), outlined: true },
  ];
  const all: BarGroup[] = rows.map((r) => {
    const mwr = measure(r, "mwr", real);
    const twr = measure(r, "twr", real);
    return {
      key: String(yearOf(r)),
      year: yearOf(r),
      label: yearLabel(r, returns.end, t),
      ...(!real && r.inflation !== null
        ? { note: t("returns.inflationNote", { rate: formatPercent(r.inflation, language) }) }
        : {}),
      values: { mwr, twr },
      display: { mwr: formatRate(mwr, language), twr: formatRate(twr, language) },
      colors: { mwr: rateColor(mwr), twr: rateColor(twr) },
      ...(r.inflation !== null
        ? {
            marker: {
              value: real ? null : r.inflation,
              display: formatPercent(r.inflation, language),
            },
          }
        : {}),
    };
  });
  // A range to choose only once all the years together are too many for their whole labels: with
  // fewer, all are shown, whatever the URL says.
  const frame = useRef<HTMLDivElement>(null);
  const { width, textWidth } = useMeasured(frame);
  const many = barAxis(width, all, textWidth).dense;
  const years = useYears(all.map((g) => g.year));
  const { span } = years;
  const zoomed = many && years.zoomed;
  const groups = many && span ? all.filter((g) => g.year >= span.from && g.year <= span.to) : all;
  const { cardId, focusCard } = useZoomCard("returns-by-year", zoomed, years.reset);
  const inflation = {
    label: real ? t("returns.inflationDeducted") : t("returns.inflation"),
    color: token("inflation"),
  };
  return (
    <Card fb="annual-returns-chart" aria-labelledby="returns-by-year" id={cardId} tabIndex={-1}>
      <Group justify="space-between" gap={12}>
        <CardTitle id="returns-by-year">
          {real ? t("returns.byYearReal") : t("returns.byYear")}
        </CardTitle>
        <Legend
          items={[
            { key: "mwr", label: t("analytics.xirr"), color: token("xirr"), kind: "bar" },
            { key: "twr", label: t("analytics.twr"), color: token("xirr"), kind: "outlined" },
            ...(real
              ? []
              : [
                  {
                    key: "inflation",
                    label: t("returns.inflation"),
                    color: token("inflation"),
                    kind: "dashed" as const,
                  },
                ]),
          ]}
        />
      </Group>
      {many && (
        <Group gap={8} align="center" wrap="wrap">
          <RangePresets
            label={t("returns.years")}
            custom={false}
            value={zoomed ? "custom" : years.preset}
            onChange={years.choose}
          />
          {zoomed && <ResetZoom onReset={years.reset} />}
        </Group>
      )}
      <div ref={frame}>
        <BarChart
          series={series}
          groups={groups}
          marker={inflation}
          showLabels={!phone}
          dir={directionOf(language)}
          onZoom={
            many
              ? (from, to) => {
                  years.zoom(from, to);
                  focusCard();
                }
              : undefined
          }
          onResetZoom={zoomed ? years.reset : undefined}
        />
      </div>
      {many && !phone && groups.length > 1 && (
        <Text fz={13} c={token("muted")}>
          {t("returns.yearsDragHint")}
        </Text>
      )}
      <Text fz={13} c={token("muted")}>
        {phone ? t("charts.tapHint") : t("analytics.xirrHint")}
      </Text>
    </Card>
  );
}

function Growth({ lens, scope, end }: { lens: Lens; scope: Scope; end: string }) {
  const { t } = useTranslation();
  // The same range controls as Home's wealth chart; its range params sit beside the page's own.
  return (
    <WealthCard
      end={end}
      lens={lens}
      scope={scope}
      titleId="returns-growth"
      title={t("returns.growth")}
      chartLabel={t("returns.growthLabel")}
      keys={GROWTH_KEYS}
      propertyNotes={false}
    />
  );
}

/** What the figures leave out or estimate: accounts the total couldn't include, what failed, the
 * accounts that rest much on estimated prices (computed, so not counted among what failed), and
 * the prices estimated between two real ones. */
function Caveats({
  returns,
  accounts,
}: {
  returns: ReturnsOut;
  accounts: readonly { id: number; display_name: string }[];
}) {
  const { t } = useTranslation();
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  const left = returns.left_out.map((id) => names.get(id) ?? String(id)).join(", ");
  // An account valued only to a day before the period's start: a caveat on the period's figures,
  // not data missing.
  const periodNotes = returns.problems.filter((p) => p.code === "valued_before_period");
  const problems = returns.problems.filter((p) => p.code !== "valued_before_period");
  if (
    returns.problems.length === 0 &&
    returns.approximate.length === 0 &&
    returns.estimated_prices.length === 0 &&
    returns.outdated.length === 0 &&
    !left
  )
    return null;
  return (
    <Stack gap={6} data-fb="caveats">
      {left && (
        <Text fz={14} fw={600} c={token("warn")} role="alert">
          {t("returns.leftOut", { count: returns.left_out.length, names: left })}
        </Text>
      )}
      {periodNotes.map((p) => (
        <Text
          key={`${p.code}:${JSON.stringify(p.params)}`}
          fz={14}
          fw={600}
          c={token("warn")}
          role="alert"
        >
          <NoteText note={p} />
        </Text>
      ))}
      <Problems problems={problems} />
      {returns.estimated_prices.map((note) => (
        <Text
          key={`${note.code}:${JSON.stringify(note.params)}`}
          fz={14}
          c={token("warn")}
          data-fb="estimated-prices"
        >
          <NoteText note={note} />
        </Text>
      ))}
      <ValueNotice entries={returns.approximate} outdated={returns.outdated} accounts={accounts} />
      {returns.approximate.length > 0 && <Approximate entries={returns.approximate} />}
    </Stack>
  );
}

/**
 * The period the whole-period figures run from: a preset (1Y, 3Y, 5Y, All) or a custom start day,
 * kept in the URL (`period`, `periodFrom`). The end stays today; the calendar years don't move.
 */
function usePeriod(today: string, exactFrom: string | null) {
  const [params, setParams] = useSearchParams();
  const chosen = asChoice(params.get(PERIOD_KEYS.range));
  // "Exact data only" needs the day the data is exact from; without one it is "All".
  const preset = effectiveChoice(chosen, exactFrom);
  const fromParam = params.get(PERIOD_KEYS.from);
  const custom = isIsoDay(fromParam) && fromParam < today ? fromParam : null;
  const years = preset === EXACT ? null : RANGE_YEARS[preset];
  const start =
    custom ?? (preset === EXACT ? exactFrom : years === null ? null : yearsBefore(today, years));
  const choose = (choice: RangeChoice) => {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (choice === "custom") {
          next.set(PERIOD_KEYS.range, chosen);
          next.set(PERIOD_KEYS.from, start ?? yearsBefore(today, 1));
        } else {
          next.set(PERIOD_KEYS.range, choice);
          next.delete(PERIOD_KEYS.from);
        }
        return next;
      },
      { replace: true },
    );
  };
  const setFrom = (from: string) => {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set(PERIOD_KEYS.range, chosen);
        next.set(PERIOD_KEYS.from, from);
        return next;
      },
      { replace: true },
    );
  };
  return { preset, custom, start, choose, setFrom };
}

function ReturnsContent() {
  const { t } = useTranslation();
  const accounts = useAccounts();
  // The scope lives in the URL (?scope=investments, ?account=3), so a link can open Returns
  // for a group or an account; the chart's range params and the open security share the query.
  const [params, setParams] = useSearchParams();
  const scopeChoice = scopeOf(params.get("scope"));
  const accountParam = Number(params.get("account"));
  const accountId = Number.isInteger(accountParam) && accountParam > 0 ? accountParam : null;
  const changeParams = (change: (next: URLSearchParams) => void) => {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        change(next);
        return next;
      },
      { replace: true },
    );
  };
  // A security's details open over the page: ?security=ID&in=ACCOUNT_ID.
  const securityParam = Number(params.get("security"));
  const inParam = Number(params.get("in"));
  const openSecurity =
    Number.isInteger(securityParam) && securityParam > 0 && Number.isInteger(inParam) && inParam > 0
      ? { id: securityParam, accountId: inParam }
      : null;
  const setOpenSecurity = (next: { id: number; accountId: number } | null) => {
    changeParams((p) => {
      if (next === null) {
        p.delete("security");
        p.delete("in");
      } else {
        p.set("security", String(next.id));
        p.set("in", String(next.accountId));
      }
    });
  };
  const setAccountId = (id: number | null) => {
    changeParams((p) => {
      if (id === null) p.delete("account");
      else p.set("account", String(id));
    });
  };
  const [realChosen, setReal] = useState(false);
  const [currency, setCurrency] = useState<(typeof CURRENCIES)[number]>("ILS");
  const [view, setView] = useState<View>("net");
  const real = realChosen && currency === "ILS";
  const lens: Lens = { currency, view };
  const scope: Scope =
    accountId !== null
      ? { account_id: accountId }
      : scopeChoice === "all"
        ? {}
        : { group: scopeChoice };
  const today = todayIso();
  // Which accounts of the scope have estimated history, from a response that covers all of it
  // (the period's own figures start later when "exact data only" is chosen).
  const summary = useSummary(lens, scope.group);
  const estimated = inScope(summary.data?.estimated_history ?? [], scope);
  const exactFrom = latestExactFrom(estimated);
  const period = usePeriod(today, exactFrom);
  const returns = useReturnsByYear(lens, scope, period.start);
  // A new period keeps the previous one's figures up, dimmed, until its own arrive (old#287); the
  // year table's "since" column and its securities stay on the period those figures are for.
  const stale = returns.isPlaceholderData;
  const shownStart = useSettled(period.start, !stale);
  const choosable = (accounts.data ?? []).filter(
    (a) => scopeChoice === "all" || a.group === scopeChoice,
  );

  const controls = (
    <Group gap={10} wrap="wrap" data-fb="filters">
      <Stack gap={6} data-fb="period">
        <RangePresets
          label={t("returns.period")}
          exact={exactFrom !== null}
          value={period.custom === null ? period.preset : "custom"}
          onChange={period.choose}
        />
        {period.custom !== null && (
          <RangeInputs
            window={{ from: period.custom, to: today }}
            min={null}
            max={today}
            fromOnly
            onChange={(next) => {
              period.setFrom(next.from);
            }}
          />
        )}
      </Stack>
      <Segmented
        label={t("returns.scope")}
        options={(["all", ...groupsIn(accounts.data, scopeChoice)] as const).map((s) => ({
          value: s,
          label: t(`returns.scopes.${s}`),
        }))}
        value={scopeChoice}
        onChange={(s) => {
          changeParams((p) => {
            if (s === "all") p.delete("scope");
            else p.set("scope", s);
            p.delete("account");
          });
        }}
      />
      <GroupHelp />
      <NativeSelect
        aria-label={t("returns.account")}
        value={accountId === null ? "" : String(accountId)}
        onChange={(e) => {
          setAccountId(e.currentTarget.value ? Number(e.currentTarget.value) : null);
        }}
        data={[
          { value: "", label: t("returns.anyAccount") },
          ...choosable.map((a) => ({ value: String(a.id), label: a.display_name })),
        ]}
        styles={{ input: { minHeight: 44, borderRadius: 12 } }}
      />
      <Segmented
        label={t("returns.mode")}
        options={[
          { value: "nominal", label: t("returns.nominal") },
          { value: "real", label: t("returns.real"), disabled: currency !== "ILS" },
        ]}
        value={real ? "real" : "nominal"}
        onChange={(m) => {
          setReal(m === "real");
        }}
      />
      <Segmented
        label={t("returns.currency")}
        options={CURRENCIES.map((c) => ({ value: c, label: t(`returns.currencies.${c}`) }))}
        value={currency}
        onChange={setCurrency}
      />
      <NativeSelect
        aria-label={t("returns.view")}
        value={view}
        onChange={(e) => {
          setView(e.currentTarget.value as View);
        }}
        data={VIEWS.map((v) => ({ value: v, label: t(`returns.views.${v}`) }))}
        styles={{ input: { minHeight: 44, borderRadius: 12 } }}
      />
    </Group>
  );

  let body;
  if (returns.isPending) {
    body = (
      <Card fb="loading">
        <CardSkeleton lines={5} />
      </Card>
    );
  } else if (returns.isError) {
    body = <ErrorState retry={() => void returns.refetch()} />;
  } else if (returns.data.rows.length === 0) {
    // Only homes their owner lives in: there is a value, and by choice no return.
    const livedIn = returns.data.properties.some((p) => p.lived_in);
    const why = returns.data.problems.length + returns.data.outdated.length > 0;
    body = (
      <>
        <Card fb="empty">
          <EmptyState
            {...(livedIn && !why
              ? {}
              : { action: { href: "#/data", label: t("analytics.toData") } })}
          >
            {why
              ? t("returns.emptyProblems")
              : t(livedIn ? "returns.emptyLivedIn" : "returns.empty")}
          </EmptyState>
        </Card>
        {why && <Caveats returns={returns.data} accounts={accounts.data ?? []} />}
        <PropertyNotes properties={returns.data.properties} returns />
      </>
    );
  } else {
    const data = returns.data;
    // Several accounts and no total: nothing here may stand for the portfolio.
    const accountIds = new Set(data.rows.map((r) => r.account_id).filter((id) => id !== null));
    const noTotal = scopeRows(data.rows).length === 0 && accountIds.size > 1;
    body = (
      <>
        <Stack
          gap={20}
          aria-busy={stale}
          data-fb="period-figures"
          style={{ opacity: stale ? 0.55 : 1, transition: "opacity 120ms" }}
        >
          {currency !== "ILS" && (
            <Text fz={14} c={token("muted")}>
              {t("returns.realInDollars")}
            </Text>
          )}
          {noTotal ? (
            <Card fb="empty">
              <EmptyState action={{ href: "#/data", label: t("analytics.toData") }}>
                {t("returns.noTotal")}
              </EmptyState>
            </Card>
          ) : (
            <>
              <Kpis returns={data} real={real} currency={currency} />
              {scopeRows(data.all_time)[0]?.risk && (
                <Card fb="risk">
                  <RiskFigures
                    row={scopeRows(data.all_time)[0]}
                    real={real}
                    currency={currency}
                    accounts={accounts.data ?? []}
                  />
                </Card>
              )}
              <AnnualBars returns={data} real={real} />
            </>
          )}
          <Caveats returns={data} accounts={accounts.data ?? []} />
          <PropertyNotes properties={data.properties} returns />
          <YearTable
            returns={data}
            real={real}
            lens={lens}
            accounts={accounts.data ?? []}
            security={openSecurity}
            onSecurity={setOpenSecurity}
            start={shownStart}
          />
          {data.year_end_transfers?.map((note) => (
            <Text
              key={`${note.code}:${JSON.stringify(note.params)}`}
              fz={13}
              c={token("muted")}
              data-fb="year-end-transfer"
            >
              <NoteText note={note} />
            </Text>
          ))}
        </Stack>
        <TagTable lens={lens} scope={scope} real={real} start={period.start} />
        {!noTotal && <Growth lens={lens} scope={scope} end={data.end} />}
      </>
    );
  }
  return (
    <Stack gap={20}>
      {controls}
      {body}
    </Stack>
  );
}

export function ReturnsPage() {
  const { t } = useTranslation();
  // A new portfolio starts from the whole of it: another portfolio's account can't stay chosen.
  const portfolioId = usePortfolio().current?.id ?? null;
  // ...and the URL's choices (scope, account, open security) go with it; a link's own params
  // stay on the first visit.
  const [, setParams] = useSearchParams();
  const seen = useRef(portfolioId);
  useEffect(() => {
    const before = seen.current;
    seen.current = portfolioId;
    // The first portfolio loading in (from none) keeps what a link put in the URL.
    if (before === null || before === portfolioId) return;
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        for (const key of RETURNS_PARAMS) next.delete(key);
        return next;
      },
      { replace: true },
    );
  }, [portfolioId, setParams]);
  return (
    <Stack gap={20} data-fb="returns">
      <PageTitle>{t("nav.returns")}</PageTitle>
      <PortfolioGate>
        <ReturnsContent key={String(portfolioId)} />
      </PortfolioGate>
    </Stack>
  );
}
