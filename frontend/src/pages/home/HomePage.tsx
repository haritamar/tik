import { Anchor, Group, Stack, Text, VisuallyHidden } from "@mantine/core";
import { Trans, useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import { EstimatedMark } from "../../analytics/EstimatedHistory";
import type { AccountHealth, AccountOut } from "../../analytics/queries";
import {
  type AllocationOut,
  DEFAULT_LENS,
  type ReturnsOut,
  type SummaryOut,
  useAccounts,
  useAccountsHealth,
  useAllocation,
  useReturnsByYear,
  useSummary,
} from "../../analytics/queries";
import { formatRate, rateColor, yearOf } from "../../analytics/rates";
import { NameList, ValueNotice } from "../../analytics/ValueNotice";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { useOpenCounts } from "../../portfolio/useOpenQuestions";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, EmptyState, ErrorState } from "../common";
import { PortfolioGate } from "../Page";
import { scopeRows } from "../returns/shape";
import { Breakdown, ClassDonut } from "./Breakdown";
import { heldAccounts, marginLoans } from "./rows";
import { StagedNotice } from "./StagedNotice";
import { WealthCard } from "./WealthCard";

const LINK_STYLE = { minHeight: 32, display: "inline-flex", alignItems: "center" } as const;

function Dagger() {
  return (
    <sup aria-hidden="true" style={{ fontSize: 16, color: token("warn") }}>
      †
    </sup>
  );
}

function NetWorthCard({
  summary,
  allocation,
  accounts,
}: {
  summary: SummaryOut;
  allocation: AllocationOut | undefined;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const total = summary.total;
  if (!total) return null;
  const money = (v: string, signed = false) =>
    formatMoney(v, summary.currency, language, { signed });
  const year = total.this_year;
  const held = heldAccounts(summary);
  // Known only before 1 January: the account has no gain or loss in this year's change.
  const before = held.filter(
    (l) => l.valued_to !== null && l.valued_to < `${summary.end.slice(0, 4)}-01-01`,
  );
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  return (
    <Card fb="net-worth" style={{ flex: "2 1 320px", gap: 6 }} aria-label={t("home.netWorth")}>
      <Text fz={15} c={token("muted")}>
        {t("home.netWorth")} · {t("home.asOf", { date: formatDate(summary.end) })}
      </Text>
      <Text component="p" m={0} fz={{ base: 36, sm: 46 }} fw={700} style={{ letterSpacing: -0.5 }}>
        <Isolated>{money(total.value)}</Isolated>
      </Text>
      <ValueNotice
        entries={summary.approximate_values}
        without={summary.left_out.map((id) => ({ id, name: names.get(id) ?? String(id) }))}
        outdated={summary.outdated}
        accounts={accounts}
      />
      {year && (
        <Text fz={15}>
          {t("home.thisYear")}{" "}
          <Isolated>
            <b>{money(year.change, true)}</b>
          </Isolated>{" "}
          = {t("home.deposits")} <Isolated>{money(year.deposits)}</Isolated> + {t("home.gain")}{" "}
          <Isolated>
            <b style={{ color: year.gain.startsWith("-") ? token("loss") : token("gain") }}>
              {money(year.gain, true)}
            </b>
          </Isolated>
          {held.length > 0 && <Dagger />} <EstimatedMark exactFrom={year.exact_from} />
        </Text>
      )}
      {year && held.length > 0 && (
        <Text fz={13} c={token("warn")}>
          {t("home.heldNote", { count: held.length })}
          {before.length > 0 && ` · ${t("home.heldBeforeYear", { count: before.length })}`}
        </Text>
      )}
      {marginLoans(allocation).map((loan) => (
        <Anchor
          key={`${String(loan.account_id)}-${loan.currency}`}
          href="#/allocation"
          fz={14}
          c={token("muted")}
          style={LINK_STYLE}
        >
          {t("home.margin", {
            amount: formatMoney(
              loan.value.replace(/^-/, ""),
              allocation?.currency ?? "ILS",
              language,
            ),
            account: names.get(loan.account_id) ?? "",
          })}
        </Anchor>
      ))}
    </Card>
  );
}

/** The by-year rows of the whole scope: the total's, or the only account's. */
export function totalYears(returns: ReturnsOut): ReturnsOut["rows"] {
  return scopeRows(returns.rows);
}

function ReturnCard({
  summary,
  returns,
  accounts,
}: {
  summary: SummaryOut;
  returns: ReturnsOut | undefined;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const total = summary.total;
  if (!total) return null;
  const thisYear = returns
    ? totalYears(returns).find((r) => yearOf(r) === Number(summary.end.slice(0, 4)))
    : undefined;
  const held = heldAccounts(summary).length;
  // Accounts in the total that the returns can't include (the total itself says the others).
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  const noReturn = (returns?.left_out ?? [])
    .filter((id) => !summary.left_out.includes(id))
    .map((id) => ({ key: id, name: names.get(id) ?? String(id) }));
  const whole = total.nominal;
  const since = formatDate(total.since);
  const real = total.real?.rate ?? null;
  return (
    <Card fb="return" style={{ flex: "1 1 260px", gap: 10 }} aria-label={t("home.returnTitle")}>
      <Text fz={15} c={token("muted")}>
        {t("home.returnTitle")}
      </Text>
      <Group gap="8px 24px" align="flex-start">
        {thisYear && (
          <Stack gap={2}>
            <Text fz={36} fw={700} c={rateColor(thisYear.mwr.rate)}>
              <Isolated>{formatRate(thisYear.mwr.rate, language)}</Isolated>
              {held > 0 && <Dagger />}
            </Text>
            <EstimatedMark exactFrom={thisYear.exact_from} />
            <Text fz={14} c={token("muted")}>
              {thisYear.start.endsWith("-01-01")
                ? t("home.ytd")
                : t("home.ytdPartial", { date: formatDate(thisYear.start) })}
            </Text>
          </Stack>
        )}
        <Stack gap={2}>
          <Text fz={36} fw={700}>
            <Isolated>{formatRate(whole.rate, language)}</Isolated>
            {held > 0 && <Dagger />}
          </Text>
          <EstimatedMark exactFrom={total.exact_from} />
          <Text fz={14} c={token("muted")}>
            {whole.annualized
              ? t("home.perYear", { date: since })
              : t("home.cumulative", { date: since })}
          </Text>
        </Stack>
      </Group>
      {real !== null && (
        <Text fz={14} c={token("muted")}>
          {total.real?.annualized
            ? t("home.realPerYear", { rate: formatRate(real, language) })
            : t("home.real", { rate: formatRate(real, language) })}
        </Text>
      )}
      {thisYear && noReturn.length > 0 && (
        <Text fz={13} c={token("warn")} data-fb="return-left-out">
          <Trans
            t={t}
            i18nKey="home.returnLeftOut"
            count={noReturn.length}
            components={{ names: <NameList items={noReturn} /> }}
          />
        </Text>
      )}
      <Anchor href="#/returns" fz={14} c={token("link")} fw={600} style={LINK_STYLE}>
        {t("home.moreReturns")}
      </Anchor>
      {held > 0 && (
        <Text fz={13} c={token("warn")}>
          {t("home.heldNote", { count: held })}
        </Text>
      )}
    </Card>
  );
}

function FreshnessCard({
  health,
  accounts,
}: {
  health: readonly AccountHealth[] | undefined;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  // Held files are shown as files waiting, so the questions here leave them out; Data's
  // badge counts both (one helper, so the numbers agree).
  const counts = useOpenCounts();
  const questions = counts?.questions ?? null;
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  const rows = health ?? [];
  // Up to date: complete, and not behind its expected report (see "Staying up to date").
  const ok = rows.filter((h) => h.status === "ok" && !h.stale).length;
  const attention = rows.filter((h) => h.status !== "ok" || h.stale);
  const waiting = counts?.heldFiles ?? rows.reduce((n, h) => n + h.held_imports, 0);
  const pill = {
    fontSize: 15,
    color: token("warn"),
    background: token("warn-soft"),
    padding: "8px 12px",
    borderRadius: 10,
    alignSelf: "flex-start",
    textDecoration: "none",
  } as const;
  return (
    <Card fb="freshness" style={{ flex: "1 1 260px", gap: 10 }} aria-label={t("home.freshness")}>
      <Text fz={15} c={token("muted")}>
        {t("home.freshness")}
      </Text>
      {health === undefined ? (
        <CardSkeleton lines={2} />
      ) : (
        <Text fz={18} fw={600}>
          {t("home.accountsUpToDate", { ok, count: rows.length })}
        </Text>
      )}
      {attention.map((h) => {
        const name = names.get(h.account_id) ?? h.label;
        return (
          <a key={h.account_id} href="#/data" style={pill}>
            <Isolated>
              {h.stale
                ? h.due_by === null
                  ? t("home.accountNoData", { name })
                  : t("home.accountDue", { name, date: formatDate(h.due_by) })
                : t("home.accountWarning", { name })}
            </Isolated>
          </a>
        );
      })}
      {waiting > 0 && (
        <a href="#/data" style={pill}>
          {t("home.filesWaiting", { count: waiting })}
        </a>
      )}
      {questions !== null && questions > 0 ? (
        <a href="#/data" style={pill}>
          {t("home.questions", { count: questions })}
        </a>
      ) : (
        questions !== null && (
          <Text fz={15} c={token("muted")}>
            {t("home.noQuestions")}
          </Text>
        )
      )}
      <Anchor href="#/data" fz={15} c={token("link")} fw={600} style={LINK_STYLE}>
        {t("home.updateData")}
      </Anchor>
    </Card>
  );
}

function HomeContent() {
  const { t } = useTranslation();
  const summary = useSummary();
  const accounts = useAccounts();
  const health = useAccountsHealth();
  const allocation = useAllocation(DEFAULT_LENS.currency);
  const returns = useReturnsByYear(DEFAULT_LENS);

  if (summary.isPending)
    return (
      <Card fb="loading">
        <CardSkeleton lines={4} />
      </Card>
    );
  if (summary.isError) return <ErrorState retry={() => void summary.refetch()} />;
  const data = summary.data;
  const accountList = accounts.data ?? [];
  // The accounts the total can't count (one that only starts after the end date isn't one).
  const leftOut = data.left_out.length;
  if (!data.total) {
    return (
      <Stack gap={20}>
        <Card fb="empty">
          <EmptyState action={{ href: "#/data", label: t("analytics.toData") }}>
            {leftOut > 0 ? t("analytics.leftOut", { count: leftOut }) : t("home.empty")}
          </EmptyState>
        </Card>
        <FreshnessCard health={health.data} accounts={accountList} />
      </Stack>
    );
  }
  return (
    <Stack gap={20}>
      <Group gap={20} align="stretch" wrap="wrap">
        <NetWorthCard summary={data} allocation={allocation.data} accounts={accountList} />
        <ReturnCard summary={data} returns={returns.data} accounts={accountList} />
        <FreshnessCard health={health.data} accounts={accountList} />
      </Group>
      {leftOut > 0 && (
        <Text fz={14} c={token("warn")}>
          {t("analytics.leftOut", { count: leftOut })}{" "}
          <Anchor href="#/data" c={token("link")} fz={14} fw={600}>
            {t("analytics.toData")}
          </Anchor>
        </Text>
      )}
      <Approximate entries={data.approximate_values} />
      <WealthCard
        end={data.end}
        returnSince={{ since: data.total.since, estimated: Boolean(data.total.exact_from) }}
      />
      <Group gap={20} align="flex-start" wrap="wrap">
        <Breakdown
          summary={data}
          accounts={accountList}
          health={health.data ?? []}
          allocation={allocation.data}
        />
        <ClassDonut
          allocation={allocation.data}
          pending={allocation.isPending}
          failed={allocation.isError}
        />
      </Group>
    </Stack>
  );
}

export function HomePage() {
  const { t } = useTranslation();
  return (
    <Stack gap={20} data-fb="home">
      <VisuallyHidden>
        <h1>{t("nav.home")}</h1>
      </VisuallyHidden>
      <PortfolioGate>
        <StagedNotice />
        <HomeContent />
      </PortfolioGate>
    </Stack>
  );
}
