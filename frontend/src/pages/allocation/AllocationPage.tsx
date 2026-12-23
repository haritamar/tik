import { Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import {
  classesSum,
  classSlices,
  classText,
  dimSlices,
  unclassifiedPart,
} from "../../analytics/classes";
import { type Estimate, EstimatedFoot } from "../../analytics/EstimatedFoot";
import { EstimatedNote } from "../../analytics/EstimatedHistory";
import { IraBadge } from "../../analytics/IraBadge";
import { NoRateText, splitLeftOut } from "../../analytics/leftOut";
import { PropertyNotes } from "../../analytics/PropertyNotes";
import {
  type AccountOut,
  type AllocationOut,
  DEFAULT_LENS,
  type Scope,
  useAccounts,
  useAllocation,
  useSecurities,
  useSummary,
} from "../../analytics/queries";
import { groupsIn, scopeOf } from "../../analytics/scopes";
import { ValueNotice } from "../../analytics/ValueNotice";
import { Donut, type DonutSlice } from "../../charts/Donut";
import { seriesColor } from "../../charts/palette";
import { useLanguage } from "../../i18n/LanguageProvider";
import {
  formatDate,
  formatMoney,
  formatMonth,
  formatPercent,
  formatPrice,
  formatUnits,
} from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { useSearchParams } from "../../lib/useSearchParams";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, EmptyState, ErrorState, Segmented } from "../common";
import { distinctNotes } from "../dataPage/Notice";
import { GroupHelp } from "../GroupHelp";
import { InfoButton } from "../InfoButton";
import { PageTitle, PortfolioGate } from "../Page";
import { ProblemList, Problems } from "../Problems";
import { SecurityDrawer } from "../returns/SecurityDrawer";

export const DIMS = ["class", "fx", "currency", "account", "region", "style", "manager"] as const;
export type Dim = (typeof DIMS)[number];
type SimpleDim = "currency" | "account";

type Holding = AllocationOut["holdings"][number];

/** Holdings largest first by their share of the net total (a float, never money compared). */
export function sortedHoldings(allocation: AllocationOut): Holding[] {
  return [...allocation.holdings].sort((a, b) => (b.weight ?? 0) - (a.weight ?? 0));
}

/** Negative cash: an account's loan, what a property's manager is owed, or its mortgage. */
export function isLoan(h: Holding): boolean {
  return h.security_id === null && h.value.startsWith("-");
}

/** The currency exposure's lines: a currency code as is, `foreign` and `unknown` worded; the
 * negative `leverage` line is not drawn (its sentence says it). Estimated ones say so. */
export function fxSlices(
  allocation: AllocationOut,
  t: (key: string) => string,
  format: { money: (v: string) => string; percent: (v: number) => string },
): DonutSlice[] {
  return allocation.by_currency_exposure
    .filter((x) => x.key !== "leverage")
    .map((x, i) => ({
      key: x.key,
      label: x.key === "foreign" || x.key === "unknown" ? t(`allocation.fx.${x.key}`) : x.key,
      weight: x.share ?? 0,
      display: x.share === null ? "—" : format.percent(x.share),
      amount: format.money(x.value),
      color: seriesColor(i),
      ...(x.estimated ? { note: t("allocation.classEstimated") } : {}),
    }));
}

/** What the currency lines add up to when a fund's figure is above 100 (a fraction above 1);
 * null without leverage. */
export function fxSum(allocation: AllocationOut): number | null {
  const share = allocation.by_currency_exposure.find((c) => c.key === "leverage")?.share ?? null;
  return share !== null && share < 0 ? 1 - share : null;
}

/** The slices of the chosen split: exposure per currency or per account, largest first. */
export function slicesOf(
  allocation: AllocationOut,
  dim: SimpleDim,
  names: ReadonlyMap<number, string>,
  iras: ReadonlySet<number>,
  format: { money: (v: string) => string; percent: (v: number) => string },
): DonutSlice[] {
  const source = dim === "currency" ? allocation.by_currency : allocation.by_account;
  return source.map((x, i) => ({
    key: x.key,
    label: dim === "currency" ? x.key : (names.get(Number(x.key)) ?? x.key),
    weight: x.share ?? 0,
    display: x.share === null ? "—" : format.percent(x.share),
    amount: format.money(x.value),
    color: seriesColor(i),
    badge: dim === "account" && iras.has(Number(x.key)) ? <IraBadge /> : null,
  }));
}

function ExposureCard({
  allocation,
  names,
  accounts,
}: {
  allocation: AllocationOut;
  names: ReadonlyMap<number, string>;
  accounts: ReadonlyMap<number, AccountOut>;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (v: string) => formatMoney(v, allocation.currency, language);
  const loans = allocation.holdings.filter(isLoan);
  const row = (label: string, value: string, strong = false) => (
    <Group key={label} justify="space-between" wrap="nowrap" gap={12}>
      <Text fz={15} c={strong ? token("text") : token("muted")} fw={strong ? 600 : 400}>
        {label}
      </Text>
      <Text fz={strong ? 20 : 15} fw={strong ? 700 : 500}>
        <Isolated>{value}</Isolated>
      </Text>
    </Group>
  );
  return (
    <Card fb="exposure" style={{ flex: "1 1 300px" }} aria-labelledby="alloc-exposure">
      <CardTitle id="alloc-exposure">{t("allocation.exposureTitle")}</CardTitle>
      {row(t("allocation.exposure"), money(allocation.exposure))}
      {loans.map((loan) =>
        row(
          names.has(loan.account_id)
            ? t(
                loan.is_owed_to_seller
                  ? "allocation.sellerOwedAt"
                  : loan.is_mortgage
                    ? "allocation.mortgageAt"
                    : accounts.get(loan.account_id)?.account_kind === "property"
                      ? "allocation.managerOwedAt"
                      : "allocation.marginAt",
                {
                  account: names.get(loan.account_id),
                },
              )
            : t(
                loan.is_owed_to_seller
                  ? "allocation.sellerOwed"
                  : loan.is_mortgage
                    ? "allocation.mortgage"
                    : "allocation.marginLoan",
              ),
          money(loan.value),
        ),
      )}
      <div style={{ borderTop: `1px solid ${token("line")}` }} />
      {row(t("allocation.netWorth"), money(allocation.total), true)}
      <Text fz={13} c={token("muted")}>
        {t("allocation.exposureNote")}
      </Text>
    </Card>
  );
}

/** "60%", and "unknown" (never 0%) for a holding with no figure; a loan has none to show. */
export function stockText(
  h: Pick<Holding, "stock_share" | "security_id" | "value">,
  percent: (v: number) => string,
  unknown: string,
): string {
  if (h.stock_share !== null) return percent(h.stock_share);
  return h.security_id === null && h.value.startsWith("-") ? "—" : unknown;
}

function StocksCard({
  allocation,
  names,
  iras,
}: {
  allocation: AllocationOut;
  names: ReadonlyMap<number, string>;
  iras: ReadonlySet<number>;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const percent = (v: number) => formatPercent(v, language, { decimals: 0 });
  const { share, coverage } = allocation.stocks;
  const accounts = allocation.by_account;
  const leftOut = allocation.left_out;
  return (
    <Card fb="stocks" aria-labelledby="alloc-stocks">
      <Group justify="space-between" wrap="nowrap" gap={8}>
        <CardTitle id="alloc-stocks">{t("allocation.stocksTitle")}</CardTitle>
        <InfoButton label={t("allocation.stocksInfoLabel")}>
          <Text fz={13}>{t("allocation.stocksInfo")}</Text>
        </InfoButton>
      </Group>
      {share === null || coverage === null ? (
        <Text fz={14} c={token("muted")}>
          {t("allocation.stocksUnknown")}
        </Text>
      ) : (
        <>
          <Text fz={28} fw={700}>
            <Isolated>{t("allocation.stocksValue", { share: percent(share) })}</Isolated>
          </Text>
          <Text fz={14} c={token("muted")}>
            {t("allocation.stocksCoverage", { coverage: percent(coverage) })}
          </Text>
        </>
      )}
      {(accounts.length > 1 || leftOut.length > 0) && (
        <Stack gap={2} aria-label={t("allocation.stocksByAccount")} role="group">
          {accounts.map((x) => (
            <Group key={x.key} justify="space-between" wrap="nowrap" gap={12}>
              <Text fz={14} c={token("muted")}>
                <Isolated>{names.get(Number(x.key)) ?? x.key}</Isolated>
                {iras.has(Number(x.key)) && <IraBadge />}
              </Text>
              <Text fz={14}>
                <Isolated>
                  {x.stock_share === null
                    ? t("allocation.stockUnknown")
                    : t("allocation.stocksAccount", {
                        share: percent(x.stock_share),
                        coverage: percent(x.stock_coverage ?? 0),
                      })}
                </Isolated>
              </Text>
            </Group>
          ))}
          {leftOut.map((id) => (
            <Group key={`left-out-${String(id)}`} justify="space-between" wrap="nowrap" gap={12}>
              <Text fz={14} c={token("muted")}>
                <Isolated>{names.get(id) ?? String(id)}</Isolated>
                {iras.has(id) && <IraBadge />}
              </Text>
              <Text fz={14} c={token("muted")}>
                {t("allocation.stocksLeftOut")}
              </Text>
            </Group>
          ))}
        </Stack>
      )}
    </Card>
  );
}

/** A managed fund's balance arrives as cash: it is the fund's balance, not cash (the API says
 * so: the account never held a security). A self-directed account's cash is cash. */
export function isFundBalance(h: Holding): boolean {
  return h.security_id === null && h.fund_balance;
}

function HoldingsTable({
  allocation,
  accounts,
  valuedTo,
  estimates,
  onOpen,
}: {
  allocation: AllocationOut;
  accounts: ReadonlyMap<number, AccountOut>;
  /** Accounts valued only to an earlier day (their latest report), marked †. */
  valuedTo: ReadonlyMap<number, string>;
  /** Accounts estimated from their investment track after their latest report. */
  estimates: ReadonlyMap<number, Estimate>;
  onOpen: (h: Holding, name: string) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const securities = useSecurities();
  const names = new Map((securities.data ?? []).map((s) => [s.id, s.name]));
  const rows = sortedHoldings(allocation);
  const money = (v: string) => formatMoney(v, allocation.currency, language);
  const share = (h: Holding) =>
    h.share === null
      ? t(
          h.is_owed_to_seller
            ? "allocation.sellerOwed"
            : h.is_mortgage
              ? "allocation.mortgage"
              : accounts.get(h.account_id)?.account_kind === "property"
                ? "allocation.managerOwed"
                : "allocation.loan",
        )
      : formatPercent(h.share, language);
  const units = (h: Holding) => (h.quantity === null ? "—" : formatUnits(h.quantity, language));
  const price = (h: Holding) =>
    h.price === null ? "—" : formatPrice(h.price, h.currency, language);
  const nameOf = (h: Holding) => {
    if (h.is_mortgage)
      return t(h.is_owed_to_seller ? "allocation.sellerOwedOn" : "allocation.mortgageOn", {
        name: accounts.get(h.account_id)?.display_name ?? String(h.account_id),
      });
    if (h.is_property) return accounts.get(h.account_id)?.display_name ?? String(h.account_id);
    if (isFundBalance(h)) return t("allocation.fundBalance");
    return h.security_id === null
      ? t("analytics.cash", { currency: h.currency })
      : (names.get(h.security_id) ?? String(h.security_id));
  };
  const name = (h: Holding) =>
    h.security_id === null ? (
      <Isolated>{nameOf(h)}</Isolated>
    ) : (
      <UnstyledButton
        onClick={() => {
          onOpen(h, nameOf(h));
        }}
        aria-label={t("allocation.openSecurity", { name: nameOf(h) })}
        style={{ color: token("link"), textAlign: "start", minHeight: 32, fontWeight: 500 }}
      >
        <Isolated>{nameOf(h)}</Isolated>
      </UnstyledButton>
    );
  const where = (h: Holding) => {
    const held = valuedTo.get(h.account_id);
    const estimate = estimates.get(h.account_id);
    return (
      <span style={{ fontSize: 13, color: token("muted") }}>
        <Isolated>
          {h.is_property || h.is_mortgage
            ? t("analytics.kinds.property")
            : accounts.get(h.account_id)?.display_name}
        </Isolated>
        {held && (
          <span style={{ color: token("warn") }}>
            {" † "}
            {estimate
              ? t("analytics.estimatedTo", { month: formatMonth(estimate.to) })
              : t("analytics.computedTo", { date: formatDate(held) })}
          </span>
        )}
      </span>
    );
  };
  const percent = (v: number) => formatPercent(v, language, { decimals: 0 });
  const stocks = (h: Holding) => (
    <>
      <Isolated>{stockText(h, percent, t("allocation.stockUnknown"))}</Isolated>
      {h.stock_estimated && (
        <span style={{ fontSize: 12, color: token("muted") }}>
          {" "}
          {t("allocation.stockEstimated")}
        </span>
      )}
    </>
  );
  const classification = (h: Holding) => {
    const text = isLoan(h)
      ? null
      : classText(h.classes, t, (c) =>
          formatPercent(c.share_of_holding ?? 0, language, { decimals: 0 }),
        );
    return (
      <>
        <Isolated>{text ?? (isLoan(h) ? "—" : t("allocation.unclassifiedLabel"))}</Isolated>
        {h.manual && (
          <span
            style={{
              marginInlineStart: 6,
              padding: "1px 8px",
              borderRadius: 999,
              fontSize: 12,
              background: token("soft"),
              color: token("text"),
            }}
          >
            {t("allocation.manualBadge")}
          </span>
        )}
      </>
    );
  };
  const key = (h: Holding) =>
    `${String(h.account_id)}-${String(h.security_id ?? h.currency)}${h.is_mortgage ? (h.is_owed_to_seller ? "-seller" : "-mortgage") : ""}`;

  return (
    <Card fb="holdings-table" padding="20px 8px 12px" aria-labelledby="alloc-holdings">
      <Group justify="space-between" px={20} gap={4}>
        <CardTitle id="alloc-holdings">{t("allocation.tableTitle")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("allocation.tableNote")}
        </Text>
      </Group>
      {phone ? (
        <ul style={{ listStyle: "none", margin: 0, padding: "0 8px" }}>
          {rows.map((h) => (
            <li
              key={key(h)}
              style={{
                borderTop: `1px solid ${token("soft")}`,
                padding: "12px 8px",
                display: "flex",
                justifyContent: "space-between",
                gap: 8,
              }}
            >
              <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                {name(h)}
                {where(h)}
                <span style={{ fontSize: 12, color: token("muted") }}>
                  {h.security_id !== null && (
                    <>
                      <Isolated>{units(h)}</Isolated> {t("allocation.unitsAt")}{" "}
                      <Isolated>{price(h)}</Isolated>
                      {" · "}
                    </>
                  )}
                  {classification(h)}
                  {" · "}
                  {t("allocation.colStocks")}: {stocks(h)}
                </span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
                <b>
                  <Isolated>{money(h.value)}</Isolated>
                </b>
                <span style={{ fontSize: 12, color: token("muted") }}>
                  <Isolated>{share(h)}</Isolated>
                </span>
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 15, minWidth: 860 }}>
            <thead>
              <tr style={{ color: token("muted"), fontSize: 13 }}>
                {(
                  [
                    ["allocation.colSecurity", "8px 20px"],
                    ["allocation.colUnits", "8px 12px"],
                    ["allocation.colPrice", "8px 12px"],
                    ["allocation.colValue", "8px 12px"],
                    ["allocation.colShare", "8px 12px"],
                    ["allocation.colCurrency", "8px 12px"],
                    ["allocation.colStocks", "8px 12px"],
                    ["allocation.colClass", "8px 20px"],
                  ] as const
                ).map(([label, padding]) => (
                  <th
                    key={label}
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding }}
                  >
                    {t(label)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((h) => (
                <tr key={key(h)} style={{ borderTop: `1px solid ${token("soft")}` }}>
                  <th
                    scope="row"
                    style={{ textAlign: "start", fontWeight: 400, padding: "10px 20px" }}
                  >
                    <div
                      style={{ display: "flex", flexDirection: "column", alignItems: "flex-start" }}
                    >
                      {name(h)}
                      {where(h)}
                    </div>
                  </th>
                  <td style={{ padding: "10px 12px" }}>
                    <Isolated>{units(h)}</Isolated>
                  </td>
                  <td style={{ padding: "10px 12px" }}>
                    <Isolated>{price(h)}</Isolated>
                  </td>
                  <td style={{ padding: "10px 12px", fontWeight: 500 }}>
                    <Isolated>{money(h.value)}</Isolated>
                  </td>
                  <td style={{ padding: "10px 12px", color: token("muted") }}>
                    <Isolated>{share(h)}</Isolated>
                  </td>
                  <td style={{ padding: "10px 12px" }}>
                    <Isolated>{h.currency}</Isolated>
                  </td>
                  <td style={{ padding: "10px 12px" }}>{stocks(h)}</td>
                  <td style={{ padding: "10px 20px", color: token("muted") }}>
                    {classification(h)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

/** Where the security names stand: a card that names securities waits for them. */
interface NamesState {
  pending: boolean;
  failed: boolean;
  retry: () => void;
}

function NamesGate({ state, children }: { state: NamesState; children: ReactNode }) {
  if (state.pending) return <CardSkeleton lines={3} />;
  if (state.failed) return <ErrorState retry={state.retry} />;
  return <>{children}</>;
}

function ConcentrationCard({
  allocation,
  accountNames,
  securityNames,
  namesState,
  onOpen,
}: {
  allocation: AllocationOut;
  /** The accounts' names: a property is named by its account. */
  accountNames: ReadonlyMap<number, string>;
  securityNames: ReadonlyMap<number, string>;
  namesState: NamesState;
  onOpen: (securityId: number) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { lines, diversified, cash, top5_share, top10_share, over } = allocation.concentration;
  const percent = (v: number | null) => (v === null ? "—" : formatPercent(v, language));
  const row = (label: string, value: string) => (
    <Group key={label} justify="space-between" wrap="nowrap" gap={12}>
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={14} fw={500}>
        <Isolated>{value}</Isolated>
      </Text>
    </Group>
  );
  return (
    <Card fb="concentration" aria-labelledby="alloc-conc">
      <CardTitle id="alloc-conc">{t("allocation.concTitle")}</CardTitle>
      <NamesGate state={namesState}>
        {lines.length === 0 ? (
          <Text fz={14} c={token("muted")}>
            {t("allocation.concNone")}
          </Text>
        ) : (
          <Stack gap={8} component="ul" style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {lines.map((line) => {
              const id = line.security_id;
              const name =
                line.account_id !== null
                  ? (accountNames.get(line.account_id) ?? String(line.account_id))
                  : id === null
                    ? (line.manager ?? line.key)
                    : (securityNames.get(id) ?? String(id));
              return (
                <li key={line.key}>
                  <Group justify="space-between" wrap="nowrap" gap={12}>
                    {id === null ? (
                      <Text fz={14}>
                        <Isolated>{name}</Isolated>
                      </Text>
                    ) : (
                      <UnstyledButton
                        onClick={() => {
                          onOpen(id);
                        }}
                        aria-label={t("allocation.openSecurity", { name })}
                        style={{ color: token("link"), textAlign: "start", minHeight: 32 }}
                      >
                        <Text fz={14} fw={500} component="span">
                          <Isolated>{name}</Isolated>
                        </Text>
                      </UnstyledButton>
                    )}
                    <Text fz={14} fw={500}>
                      <Isolated>{percent(line.share)}</Isolated>
                    </Text>
                  </Group>
                  {over.includes(line.key) && (
                    <Text fz={13} c={token("warn")}>
                      {line.account_id !== null
                        ? t("allocation.concOverProperty")
                        : id === null
                          ? t("allocation.concOverManager")
                          : t("allocation.concOver")}
                    </Text>
                  )}
                </li>
              );
            })}
          </Stack>
        )}
        <div style={{ borderTop: `1px solid ${token("line")}` }} />
        {row(t("allocation.concDiversified"), percent(diversified.share))}
        {row(t("allocation.concCash"), percent(cash.share))}
        {row(t("allocation.concTop5"), percent(top5_share))}
        {row(t("allocation.concTop10"), percent(top10_share))}
      </NamesGate>
    </Card>
  );
}

function UnclassifiedCard({
  holdings,
  securityNames,
  namesState,
  onOpen,
}: {
  holdings: readonly Holding[];
  securityNames: ReadonlyMap<number, string>;
  namesState: NamesState;
  onOpen: (securityId: number) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  // One entry per security: a security held in several accounts is split the same in each.
  const parts = new Map<number, NonNullable<ReturnType<typeof unclassifiedPart>>>();
  for (const h of holdings) {
    const part = unclassifiedPart(h);
    if (part !== null && h.security_id !== null && !parts.has(h.security_id))
      parts.set(h.security_id, part);
  }
  if (parts.size === 0) return null;
  const full = [...parts].filter(([, p]) => p.kind === "full").map(([id]) => id);
  const partly = [...parts].flatMap(([id, p]) =>
    p.kind === "partly" ? [{ id, share: p.share }] : [],
  );
  const named = !namesState.pending && !namesState.failed;
  const list = (items: readonly { id: number; share?: number | null }[], fb: string) => (
    <Stack gap={0} component="ul" data-fb={fb} style={{ listStyle: "none", margin: 0, padding: 0 }}>
      {items.map(({ id, share }) => {
        const name = securityNames.get(id) ?? String(id);
        return (
          <li key={id}>
            <UnstyledButton
              onClick={() => {
                onOpen(id);
              }}
              aria-label={t("allocation.openSecurity", { name })}
              style={{ color: token("link"), textAlign: "start", minHeight: 32 }}
            >
              <Text fz={14} fw={500} component="span">
                <Isolated>{name}</Isolated>
              </Text>
            </UnstyledButton>
            {share !== undefined && share !== null && (
              <Text fz={14} component="span">
                {t("allocation.unclassifiedPartShare", {
                  share: formatPercent(share, language, { decimals: 0 }),
                })}
              </Text>
            )}
          </li>
        );
      })}
    </Stack>
  );
  return (
    <Card
      fb="unclassified"
      style={{ background: token("warn-soft") }}
      aria-label={t("allocation.unclassified", { count: parts.size })}
    >
      <Text fz={15} fw={600} c={token("warn")}>
        {t("allocation.unclassified", { count: parts.size })}
      </Text>
      {full.length > 0 && (
        <Stack gap={4}>
          <Text fz={14}>{t("allocation.unclassifiedBody")}</Text>
          {named &&
            list(
              full.map((id) => ({ id })),
              "unclassified-full",
            )}
        </Stack>
      )}
      {partly.length > 0 && (
        <Stack gap={4}>
          <Text fz={14}>{t("allocation.unclassifiedPartlyBody")}</Text>
          {named && list(partly, "unclassified-partly")}
        </Stack>
      )}
      {/* Only the lists need names: one skeleton (or retry) stands in for both. */}
      <NamesGate state={namesState}>{null}</NamesGate>
    </Card>
  );
}

function SplitCard({
  allocation,
  dim,
  names,
  securityNames,
  iras,
}: {
  allocation: AllocationOut;
  dim: Dim;
  names: ReadonlyMap<number, string>;
  securityNames: ReadonlyMap<number, string>;
  /** The accounts run as an IRA. */
  iras: ReadonlySet<number>;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const format = { language, currency: allocation.currency, t };
  const slices =
    dim === "class"
      ? classSlices(allocation, format)
      : dim === "region"
        ? dimSlices(allocation.by_region, "region", format)
        : dim === "style"
          ? dimSlices(allocation.by_style, "style", format)
          : dim === "manager"
            ? dimSlices(allocation.by_manager, "manager", format, securityNames)
            : dim === "fx"
              ? fxSlices(allocation, t, {
                  money: (v) => formatMoney(v, allocation.currency, language),
                  percent: (v) => formatPercent(v, language),
                })
              : slicesOf(allocation, dim, names, iras, {
                  money: (v) => formatMoney(v, allocation.currency, language),
                  percent: (v) => formatPercent(v, language),
                });
  const title = t(`allocation.by.${dim}`);
  const leverage =
    dim === "class" ? classesSum(allocation) : dim === "fx" ? fxSum(allocation) : null;
  const estimated = dim === "class" && allocation.by_class.some((c) => c.estimated);
  const fxEstimated = dim === "fx" && allocation.by_currency_exposure.some((c) => c.estimated);
  return (
    <Card
      fb="split"
      style={{ flex: "2 1 320px" }}
      aria-labelledby="alloc-split"
      component="section"
    >
      <CardTitle id="alloc-split">{title}</CardTitle>
      <Donut
        slices={slices}
        label={title}
        idle={{
          label: t("allocation.totalExposure"),
          value: formatMoney(allocation.exposure, allocation.currency, language, {
            compact: true,
          }),
        }}
      />
      {leverage !== null && (
        <Text fz={14} c={token("muted")}>
          <Isolated>
            {t(dim === "fx" ? "allocation.fxLeverageLine" : "allocation.leverageLine", {
              sum: formatPercent(leverage, language, { decimals: 0 }),
            })}
          </Isolated>
        </Text>
      )}
      {estimated && (
        <Group gap={4} wrap="nowrap">
          <Text fz={13} c={token("warn")}>
            {t("allocation.classEstimated")}
          </Text>
          <InfoButton label={t("allocation.classInfoLabel")}>
            <Text fz={13}>{t("allocation.classInfo")}</Text>
          </InfoButton>
        </Group>
      )}
      {dim === "fx" && (
        <Group gap={4} wrap="nowrap">
          {fxEstimated && (
            <Text fz={13} c={token("warn")}>
              {t("allocation.classEstimated")}
            </Text>
          )}
          <InfoButton label={t("allocation.fxInfoLabel")}>
            <Text fz={13}>{t("allocation.fxInfo")}</Text>
          </InfoButton>
        </Group>
      )}
    </Card>
  );
}

function AllocationContent() {
  const { t } = useTranslation();
  const [dim, setDim] = useState<Dim>("class");
  const [drawer, setDrawer] = useState<{ id: number; name: string; accountId: number } | null>(
    null,
  );
  // The group lives in the URL (?scope=investments|retirement; absent or unknown = all), like
  // Returns; every request on the page takes it, so no figure is of another group.
  const [params, setParams] = useSearchParams();
  const scopeChoice = scopeOf(params.get("scope"));
  const scope: Scope = scopeChoice === "all" ? {} : { group: scopeChoice };
  const allocation = useAllocation(DEFAULT_LENS.currency, scope);
  const accounts = useAccounts();
  const securities = useSecurities();
  const securityNames = new Map((securities.data ?? []).map((s) => [s.id, s.name]));
  const namesState: NamesState = {
    pending: securities.isPending,
    failed: securities.isError,
    retry: () => void securities.refetch(),
  };
  const summary = useSummary(DEFAULT_LENS, scope.group);
  const valuedTo = new Map(
    (summary.data?.lines ?? []).flatMap((l) =>
      l.account_id !== null && l.valued_to !== null ? [[l.account_id, l.valued_to] as const] : [],
    ),
  );
  const byId = new Map((accounts.data ?? []).map((a) => [a.id, a]));
  const names = new Map((accounts.data ?? []).map((a) => [a.id, a.display_name]));
  const iras = new Set((accounts.data ?? []).flatMap((a) => (a.is_ira ? [a.id] : [])));

  const scopeControl = (
    <Group gap={10} wrap="wrap" data-fb="scope">
      <Segmented
        label={t("returns.scope")}
        options={(["all", ...groupsIn(accounts.data, scopeChoice)] as const).map((s) => ({
          value: s,
          label: t(`returns.scopes.${s}`),
        }))}
        value={scopeChoice}
        onChange={(s) => {
          setParams(
            (prev) => {
              const next = new URLSearchParams(prev);
              if (s === "all") next.delete("scope");
              else next.set("scope", s);
              return next;
            },
            { replace: true },
          );
        }}
      />
      <GroupHelp />
    </Group>
  );
  const withScope = (body: ReactNode) => (
    <Stack gap={20}>
      {scopeControl}
      {body}
    </Stack>
  );
  if (allocation.isPending || accounts.isPending)
    return withScope(
      <Card fb="loading">
        <CardSkeleton lines={5} />
      </Card>,
    );
  if (allocation.isError) return withScope(<ErrorState retry={() => void allocation.refetch()} />);
  const data = allocation.data;
  if (data.holdings.length === 0) {
    const { noRate, others } = splitLeftOut(data, accounts.data ?? []);
    return withScope(
      <Card fb="empty">
        {noRate.length > 0 && (
          <EmptyState>
            <NoRateText properties={noRate} />
          </EmptyState>
        )}
        {(others > 0 || noRate.length === 0) && (
          <EmptyState action={{ href: "#/data", label: t("analytics.toData") }}>
            {others > 0
              ? t("analytics.leftOut", { count: others })
              : data.problems.length > 0
                ? t("analytics.problems", { count: distinctNotes(data.problems).length })
                : scopeChoice === "all"
                  ? t("allocation.empty")
                  : t("allocation.emptyGroup")}
          </EmptyState>
        )}
        <ProblemList problems={data.problems} />
      </Card>,
    );
  }
  const openSecurity = (id: number) => {
    const holding = data.holdings.find((h) => h.security_id === id);
    setDrawer({
      id,
      name: securityNames.get(id) ?? String(id),
      accountId: holding?.account_id ?? 0,
    });
  };
  return (
    <Stack gap={20}>
      {scopeControl}
      <Group gap={12} wrap="wrap" justify="space-between" data-fb="filters">
        <Segmented
          label={t("allocation.splitBy")}
          options={DIMS.map((d) => ({ value: d, label: t(`allocation.dims.${d}`) }))}
          value={dim}
          onChange={setDim}
        />
        <Text fz={14} c={token("muted")}>
          {t("allocation.asOf", { date: formatDate(data.day) })}
        </Text>
      </Group>
      <ValueNotice
        entries={data.approximate}
        without={data.left_out.map((id) => ({
          id,
          name: byId.get(id)?.display_name ?? String(id),
        }))}
        outdated={data.outdated}
        accounts={accounts.data ?? []}
      />
      <Group gap={20} align="stretch" wrap="wrap">
        <SplitCard
          allocation={data}
          dim={dim}
          names={names}
          securityNames={securityNames}
          iras={iras}
        />
        <Stack gap={20} style={{ flex: "1 1 300px" }}>
          <ExposureCard allocation={data} names={names} accounts={byId} />
          <StocksCard allocation={data} names={names} iras={iras} />
          <ConcentrationCard
            allocation={data}
            accountNames={names}
            securityNames={securityNames}
            namesState={namesState}
            onOpen={openSecurity}
          />
          <UnclassifiedCard
            holdings={data.holdings}
            securityNames={securityNames}
            namesState={namesState}
            onOpen={openSecurity}
          />
        </Stack>
      </Group>
      <Approximate entries={data.approximate} />
      <EstimatedFoot estimates={data.estimates} />
      <PropertyNotes properties={data.properties} />
      <EstimatedNote history={data.estimated_history} />
      <Problems problems={data.problems} />
      <HoldingsTable
        allocation={data}
        accounts={byId}
        valuedTo={valuedTo}
        estimates={new Map(data.estimates.map((e) => [e.account_id, e]))}
        onOpen={(h, name) => {
          setDrawer({ id: h.security_id ?? 0, name, accountId: h.account_id });
        }}
      />
      <SecurityDrawer
        security={drawer}
        lens={DEFAULT_LENS}
        accountName={drawer ? (names.get(drawer.accountId) ?? "") : ""}
        onClose={() => {
          setDrawer(null);
        }}
      />
    </Stack>
  );
}

export function AllocationPage() {
  const { t } = useTranslation();
  const portfolioId = usePortfolio().current?.id ?? null;
  return (
    <Stack gap={20} data-fb="allocation">
      <PageTitle>{t("nav.allocation")}</PageTitle>
      <PortfolioGate>
        <AllocationContent key={String(portfolioId)} />
      </PortfolioGate>
    </Stack>
  );
}
