import { Anchor, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "wouter";

import { classesSum, classSlices, unclassifiedShare } from "../../analytics/classes";
import { EstimatedMark, latestExactFrom } from "../../analytics/EstimatedHistory";
import {
  type AccountHealth,
  type AccountOut,
  type AllocationOut,
  type SummaryOut,
  useSecurities,
  useSecurityReturnsOf,
} from "../../analytics/queries";
import { formatRate, rateColor } from "../../analytics/rates";
import { Donut } from "../../charts/Donut";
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
import { PHONE_QUERY } from "../../shell/nav";
import { token, type TokenName } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle } from "../common";
import { NoteText } from "../dataPage/Notice";
import { GroupHelp } from "../GroupHelp";
import { accountNotes, type BreakdownRow, buildBreakdown, visibleRows } from "./rows";
import { useWaitingReports } from "./StagedNotice";

function Chevron({ open, rtl }: { open: boolean; rtl: boolean }) {
  const closed = rtl ? 90 : -90;
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      aria-hidden="true"
      style={{ transform: `rotate(${String(open ? 0 : closed)}deg)` }}
    >
      <polyline
        points="6 9 12 15 18 9"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/** Each security's return inside the open accounts, keyed "account-security". */
function useSecurityRates(open: ReadonlySet<string>, rows: readonly BreakdownRow[]) {
  const ids = rows
    .flatMap((r) => [r, ...r.children])
    .filter((r) => r.kind === "account" && r.accountId !== undefined && open.has(r.key))
    .map((r) => r.accountId ?? 0);
  const found = useSecurityReturnsOf(ids);
  const rates = new Map<string, number | null>();
  found.forEach((q, i) => {
    for (const row of q.data?.rows ?? []) {
      rates.set(`${String(ids[i])}-${String(row.security_id)}`, row.mwr.rate);
    }
  });
  return rates;
}

export function Breakdown({
  summary,
  accounts,
  health,
  allocation,
}: {
  summary: SummaryOut;
  accounts: readonly AccountOut[];
  health: readonly AccountHealth[];
  allocation: AllocationOut | undefined;
}) {
  const { t } = useTranslation();
  const [, navigate] = useLocation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const rtl = language === "he";
  const rows = buildBreakdown({ summary, accounts, health, allocation });
  const [open, setOpen] = useState<Set<string>>(
    () =>
      new Set(
        rows
          .filter((r) => r.kind === "group")
          .slice(0, 1)
          .map((r) => r.key),
      ),
  );
  const securities = useSecurities();
  const securityNames = new Map((securities.data ?? []).map((s) => [s.id, s.name]));
  const rates = useSecurityRates(open, rows);
  const shown = visibleRows(rows, open);
  // Accounts with a report waiting for approval: their figures are from before it.
  const waiting = new Set(useWaitingReports().map((imp) => imp.account_id));

  const toggle = (key: string) => {
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const nameOf = (row: BreakdownRow): string => {
    if (row.kind === "total") return t("home.total");
    if (row.kind === "group" && row.group) return t(`analytics.groups.${row.group}`);
    if (row.property) return t("analytics.kinds.property");
    if (row.cash) return t("analytics.cash", { currency: row.cash });
    if (row.kind === "holding")
      return securityNames.get(row.securityId ?? -1) ?? String(row.securityId);
    return row.name ?? "";
  };
  const subOf = (row: BreakdownRow): string => {
    if (row.kind === "group") return t("home.accounts", { count: row.accounts ?? 0 });
    if (row.kind === "account" && row.accountKind) return t(`analytics.kinds.${row.accountKind}`);
    return "";
  };
  const xirrOf = (row: BreakdownRow): number | null =>
    row.kind === "holding"
      ? (rates.get(`${String(row.accountId)}-${String(row.securityId)}`) ?? null)
      : row.xirr;
  const background = (row: BreakdownRow): string => {
    const name: TokenName =
      row.kind === "group"
        ? "row-head"
        : row.level === 2 || row.kind === "holding"
          ? "sub-row"
          : "card";
    return token(name);
  };
  const money = (v: string) => formatMoney(v, summary.currency, language);
  const units = (row: BreakdownRow) =>
    row.quantity == null ? "—" : formatUnits(row.quantity, language);
  const priceOf = (row: BreakdownRow) =>
    row.price == null ? "—" : formatPrice(row.price, row.priceCurrency ?? "", language);
  const share = (v: number | null) => (v === null ? "—" : formatPercent(v, language));
  const dagger = (row: BreakdownRow) =>
    Boolean(row.valuedTo) || row.held === true || row.estimated === true ? (
      <span aria-hidden="true" style={{ color: token("warn") }}>
        †
      </span>
    ) : null;

  const toggleButton = (row: BreakdownRow, size: number) => {
    const isOpen = open.has(row.key);
    const name = nameOf(row);
    return (
      <button
        type="button"
        onClick={() => {
          toggle(row.key);
        }}
        aria-expanded={isOpen}
        aria-label={isOpen ? t("home.close", { name }) : t("home.open", { name })}
        style={{
          width: size,
          height: size,
          flex: "none",
          border: "none",
          borderRadius: 8,
          background: token("soft"),
          color: token("text"),
          cursor: "pointer",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          padding: 0,
        }}
      >
        <Chevron open={isOpen} rtl={rtl} />
      </button>
    );
  };

  /** Where a row leads on Returns (its query): a group or account scoped to it, a security's
   * details. */
  const queryOf = (row: BreakdownRow): string | null => {
    if (row.kind === "group" && row.group) return `scope=${row.group}`;
    if (row.kind === "account" && row.accountId !== undefined)
      return `account=${String(row.accountId)}`;
    if (row.kind === "holding" && row.securityId != null && row.accountId !== undefined) {
      const account = String(row.accountId);
      return `account=${account}&security=${String(row.securityId)}&in=${account}`;
    }
    return null;
  };
  const nameText = (row: BreakdownRow) => {
    const query = queryOf(row);
    return query ? (
      <Anchor
        // The query sits before the hash, where the router reads it; opened in a new tab it
        // loads as is, and a plain click goes through the router.
        href={`?${query}#/returns`}
        onClick={(e) => {
          if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
          e.preventDefault();
          navigate(`/returns?${query}`);
        }}
        c={token("link")}
        fz="inherit"
        fw="inherit"
        aria-label={t("home.openReturns", { name: nameOf(row) })}
      >
        <Isolated>{nameOf(row)}</Isolated>
      </Anchor>
    ) : (
      <Isolated>{nameOf(row)}</Isolated>
    );
  };

  const nameCell = (row: BreakdownRow, size: number) => (
    <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
      {row.children.length > 0 ? (
        toggleButton(row, size)
      ) : (
        <span style={{ width: size, flex: "none" }} />
      )}
      <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
        <span
          style={{ fontWeight: row.level === 0 ? 600 : 400, fontSize: row.level === 2 ? 14 : 15 }}
        >
          {nameText(row)}
          {dagger(row)}
        </span>
        {subOf(row) && <span style={{ fontSize: 13, color: token("muted") }}>{subOf(row)}</span>}
        {row.kind === "account" && row.accountId !== undefined && waiting.has(row.accountId) && (
          <span style={{ fontSize: 13, color: token("warn") }}>{t("home.staged.account")}</span>
        )}
      </div>
    </div>
  );

  return (
    <Card
      fb="breakdown"
      style={{ flex: "999 1 560px" }}
      padding="20px 8px 12px"
      aria-labelledby="home-breakdown"
    >
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 4,
          padding: "0 20px",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
          <CardTitle id="home-breakdown">{t("home.breakdown")}</CardTitle>
          {rows.some((r) => r.kind === "group") && <GroupHelp />}
        </div>
        <Text fz={14} c={token("muted")}>
          {t("home.breakdownHint")}
        </Text>
      </div>
      {phone ? (
        <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {shown.map((row) => {
            const rate = xirrOf(row);
            return (
              <li
                key={row.key}
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  padding: "10px 12px",
                  paddingInlineStart: 12 + row.level * 16,
                  borderTop: `1px solid ${token("soft")}`,
                  background: background(row),
                }}
              >
                <div style={{ flex: 1, minWidth: 0 }}>{nameCell(row, 44)}</div>
                <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
                  <span style={{ fontWeight: row.level === 0 ? 600 : 400 }}>
                    <Isolated>{money(row.value)}</Isolated>
                  </span>
                  {row.kind === "holding" && (
                    <span style={{ fontSize: 12, color: token("muted") }}>
                      <Isolated>{units(row)}</Isolated> {t("home.unitsAt")}{" "}
                      <Isolated>{priceOf(row)}</Isolated>
                    </span>
                  )}
                  <span style={{ fontSize: 12, color: token("muted") }}>
                    <Isolated>{share(row.share)}</Isolated> · XIRR{" "}
                    <Isolated>
                      <b style={{ color: rateColor(rate) }}>{formatRate(rate, language)}</b>
                    </Isolated>{" "}
                    <EstimatedMark exactFrom={row.exactFrom} />
                  </span>
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 15, minWidth: 720 }}>
            <thead>
              <tr style={{ color: token("muted"), fontSize: 13 }}>
                {[
                  ["home.colAccount", "8px 20px"],
                  ["home.colUnits", "8px 12px"],
                  ["home.colPrice", "8px 12px"],
                  ["home.colValue", "8px 12px"],
                  ["home.colShare", "8px 12px"],
                  ["home.colXirr", "8px 12px"],
                  ["home.colAsOf", "8px 20px"],
                ].map(([key, padding]) => (
                  <th
                    key={key}
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding }}
                  >
                    {t(key ?? "")}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map((row) => {
                const rate = xirrOf(row);
                return (
                  <tr
                    key={row.key}
                    style={{ borderTop: `1px solid ${token("soft")}`, background: background(row) }}
                  >
                    <th
                      scope="row"
                      style={{
                        textAlign: "start",
                        fontWeight: "inherit",
                        padding: "12px 20px",
                        paddingInlineStart: 20 + row.level * 32,
                      }}
                    >
                      {nameCell(row, 28)}
                    </th>
                    <td style={{ padding: 12, color: token("muted") }}>
                      {row.kind === "holding" && <Isolated>{units(row)}</Isolated>}
                    </td>
                    <td style={{ padding: 12, color: token("muted") }}>
                      {row.kind === "holding" && <Isolated>{priceOf(row)}</Isolated>}
                    </td>
                    <td style={{ padding: 12, fontWeight: row.level === 0 ? 600 : 400 }}>
                      <Isolated>{money(row.value)}</Isolated>
                    </td>
                    <td style={{ padding: 12, width: 160 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                        <div
                          style={{
                            flex: 1,
                            height: 6,
                            background: token("soft"),
                            borderRadius: 999,
                            overflow: "hidden",
                          }}
                        >
                          <div
                            style={{
                              height: "100%",
                              width: `${String(Math.max(1, Math.min(100, 100 * (row.share ?? 0))))}%`,
                              background: token("series-1"),
                              borderRadius: 999,
                            }}
                          />
                        </div>
                        <span style={{ fontSize: 13, color: token("muted"), minWidth: 44 }}>
                          <Isolated>{share(row.share)}</Isolated>
                        </span>
                      </div>
                    </td>
                    <td style={{ padding: 12, color: rateColor(rate), fontWeight: 500 }}>
                      <Isolated>{formatRate(rate, language)}</Isolated>{" "}
                      <EstimatedMark exactFrom={row.exactFrom} />
                    </td>
                    <td
                      style={{
                        padding: "12px 20px",
                        fontSize: 14,
                        color: row.valuedTo ? token("warn") : token("muted"),
                      }}
                    >
                      {row.estimatedTo
                        ? t("analytics.estimatedTo", { month: formatMonth(row.estimatedTo) })
                        : row.asOf
                          ? formatDate(row.asOf)
                          : ""}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {shown.some((r) => (r.valuedTo && !r.estimatedTo) || r.held) && (
        <Text fz={13} c={token("muted")} px={20}>
          {t("analytics.heldFoot")}{" "}
          <Anchor href="#/data" c={token("link")} fz={13} fw={600}>
            {t("analytics.toData")}
          </Anchor>
        </Text>
      )}
      {shown.some((r) => r.estimatedTo || r.estimated) && (
        <Text fz={13} c={token("muted")} px={20}>
          {t("analytics.estimatedFoot")}
        </Text>
      )}
      {latestExactFrom(summary.estimated_history) !== null && (
        <Text fz={13} c={token("muted")} px={20}>
          {t("analytics.estimatedHistory.foot", {
            date: formatDate(latestExactFrom(summary.estimated_history) ?? ""),
          })}
        </Text>
      )}
      {accountNotes(summary, accounts).map(({ key, account, note }) => (
        <Text key={key} fz={13} c={token("muted")} px={20} data-fb="account-note">
          <bdi>{account}</bdi>: <NoteText note={note} />
        </Text>
      ))}
    </Card>
  );
}

/** The donut by asset class (funds looked through), the leverage line and a link to Allocation. */
export function ClassDonut({
  allocation,
  pending,
  failed,
}: {
  allocation: AllocationOut | undefined;
  pending: boolean;
  failed: boolean;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  if (failed) return null;
  if (pending)
    return (
      <Card fb="class-donut" style={{ flex: "1 1 300px" }} padding="22px 24px">
        <CardSkeleton lines={4} />
      </Card>
    );
  const slices = allocation
    ? classSlices(allocation, { language, currency: allocation.currency, t })
    : [];
  const leverage = allocation ? classesSum(allocation) : null;
  const unclassified = allocation ? unclassifiedShare(allocation) : 0;
  return (
    <Card
      fb="class-donut"
      style={{ flex: "1 1 300px" }}
      padding="22px 24px"
      aria-labelledby="home-by-class"
    >
      <CardTitle id="home-by-class">{t("home.byClass")}</CardTitle>
      {slices.length > 0 && (
        <Donut slices={slices} label={t("home.byClass")} centerLabel={t("home.largest")} />
      )}
      {leverage !== null && (
        <Text fz={13} c={token("muted")}>
          <Isolated>
            {t("allocation.leverageLine", {
              sum: formatPercent(leverage, language, { decimals: 0 }),
            })}
          </Isolated>
        </Text>
      )}
      {unclassified > 0 && (
        <Text fz={13} c={token("warn")}>
          <Isolated>
            {t("home.unclassifiedShare", { share: formatPercent(unclassified, language) })}
          </Isolated>
        </Text>
      )}
      <Text fz={13} c={token("muted")}>
        {t("home.byClassNote")}
      </Text>
      <Anchor
        href="#/allocation"
        fz={14}
        c={token("link")}
        fw={600}
        style={{ minHeight: 32, display: "inline-flex", alignItems: "center" }}
      >
        {t("home.fullAllocation")}
      </Anchor>
    </Card>
  );
}
