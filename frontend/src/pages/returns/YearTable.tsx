import { Anchor, Stack, Text, UnstyledButton } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { EstimatedMark, EstimatedNote, latestExactFrom } from "../../analytics/EstimatedHistory";
import {
  type AccountOut,
  type Lens,
  type ReturnsOut,
  useSecurities,
  useSecurityReturns,
  useSecurityYearsOf,
} from "../../analytics/queries";
import { formatRate, type PeriodOut } from "../../analytics/rates";
import { useSecurityName } from "../../analytics/securityNames";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../common";
import { PastToggle, splitPast, usePastHoldings } from "../PastHoldings";
import { RiskCells, RiskLine, useRiskColumns } from "./Risk";
import { SecurityDrawer } from "./SecurityDrawer";
import { accountTable, byYear, cellColors, measure, yearsIn } from "./shape";

interface Line {
  key: string;
  name: ReactNode;
  whole: PeriodOut | undefined;
  years: Map<number, PeriodOut>;
  heldTo?: string | null;
  /** Estimated from its investment track after its latest report: says so instead of the date. */
  estimatedTo?: string | null;
  /** A security: held at the end of the scope (null or undefined: unknown, counts as held). */
  held?: boolean | null | undefined;
}

function Chevron({ open, rtl }: { open: boolean; rtl: boolean }) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      aria-hidden="true"
      style={{ transform: `rotate(${String(open ? 0 : rtl ? 90 : -90)}deg)` }}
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

function Cell({
  rate,
  label,
  exactFrom,
}: {
  rate: number | null;
  label?: string;
  exactFrom?: string | null | undefined;
}) {
  const { language } = useLanguage();
  const colors = cellColors(rate);
  return (
    <span
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        padding: "5px 8px",
        borderRadius: 8,
        fontSize: 14,
        ...colors,
      }}
    >
      {label && <span style={{ fontSize: 11 }}>{label}</span>}
      <Isolated>{formatRate(rate, language)}</Isolated>
      <EstimatedMark exactFrom={exactFrom} />
    </span>
  );
}

/** The securities of one account, each with its return inside that account. */
function useSecurityLines(
  accountId: number,
  lens: Lens,
  open: (id: number, name: string) => void,
  start: string | null,
): { lines: Line[]; pending: boolean; error: boolean; retry: () => void } {
  const found = useSecurityReturns(accountId, lens, start);
  const nameOf = useSecurityName();
  const ids = (found.data?.rows ?? []).flatMap((r) =>
    r.security_id === null ? [] : [r.security_id],
  );
  const years = useSecurityYearsOf(ids, lens, { account_id: accountId });
  const lines = (found.data?.rows ?? []).map((row, i) => {
    const name = nameOf(row.security_id, row.name);
    return {
      key: `security-${String(accountId)}-${String(row.security_id)}`,
      name: (
        <UnstyledButton
          onClick={() => {
            open(row.security_id ?? 0, name);
          }}
          style={{ color: token("link"), textAlign: "start", minHeight: 32, fontSize: 14 }}
        >
          <Isolated>{name}</Isolated>
        </UnstyledButton>
      ),
      whole: row,
      held: row.held_at_end,
      years: byYear(years[i]?.data?.rows ?? []),
    };
  });
  return {
    lines,
    pending: found.isPending,
    error: found.isError,
    retry: () => void found.refetch(),
  };
}

function SecurityLines({
  accountId,
  lens,
  start,
  render,
  state,
  onOpen,
}: {
  accountId: number;
  lens: Lens;
  start: string | null;
  render: (lines: Line[]) => ReactNode;
  /** Wraps a loading, error or empty state for its place (a table row, a list item). */
  state: (node: ReactNode) => ReactNode;
  onOpen: (id: number, name: string) => void;
}) {
  const { t } = useTranslation();
  const { lines, pending, error, retry } = useSecurityLines(accountId, lens, onOpen, start);
  if (pending) return state(<CardSkeleton lines={2} />);
  if (error) return state(<ErrorState retry={retry} />);
  if (lines.length === 0)
    return state(
      <Text fz={13} c={token("muted")} px={20}>
        {t("returns.securitiesEmpty")}
      </Text>,
    );
  return <PastAware lines={lines} render={render} state={state} />;
}

/** Held securities first; the past ones behind a control (one `?past=1` for every account). */
function PastAware({
  lines,
  render,
  state,
}: {
  lines: Line[];
  render: (lines: Line[]) => ReactNode;
  state: (node: ReactNode) => ReactNode;
}) {
  const [past, setPast] = usePastHoldings();
  const { visible, hidden, control } = splitPast(lines, (l) => l.held, past);
  return (
    <>
      {render(visible)}
      {control &&
        state(
          <PastToggle
            shown={past}
            count={hidden}
            onToggle={() => {
              setPast(!past);
            }}
          />,
        )}
    </>
  );
}

/** XIRR by account and year, tinted by sign; an account opens to its securities. */
export function YearTable({
  returns,
  real,
  lens,
  accounts,
  security,
  onSecurity,
  start = null,
}: {
  returns: ReturnsOut;
  real: boolean;
  lens: Lens;
  accounts: readonly AccountOut[];
  /** The security whose details are open (kept in the URL by the page), and how to change it. */
  security: { id: number; accountId: number } | null;
  onSecurity: (next: { id: number; accountId: number } | null) => void;
  /** The chosen period's first day, when one is chosen: the whole-period column is from it. */
  start?: string | null;
}) {
  const { t } = useTranslation();
  const allLabel =
    start === null ? t("returns.colAll") : t("returns.colSince", { date: formatDate(start) });
  const { language } = useLanguage();
  const rtl = language === "he";
  const riskColumns = useRiskColumns();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const [open, setOpen] = useState<ReadonlySet<number>>(new Set());
  const securities = useSecurities();
  const drawer = security
    ? {
        ...security,
        name: (securities.data ?? []).find((x) => x.id === security.id)?.name ?? "",
      }
    : null;
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  const years = yearsIn(returns.rows);
  // Time runs left to right: in a right-to-left table the newest year is listed first.
  const columns = rtl ? [...years].reverse() : years;
  const partial = new Set(
    returns.rows.filter((r) => r.partial).map((r) => Number(r.start.slice(0, 4))),
  );
  const table = accountTable(returns);

  const toggle = (id: number) => {
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };
  const toggleButton = (id: number, name: string, size: number) => {
    const isOpen = open.has(id);
    return (
      <button
        type="button"
        onClick={() => {
          toggle(id);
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
  const heldNote = (line: Line) =>
    line.heldTo ? (
      <span style={{ fontSize: 12, fontWeight: 400, color: token("warn") }}>
        {line.estimatedTo
          ? t("analytics.estimatedTo", { month: formatMonth(line.estimatedTo) })
          : t("analytics.computedTo", { date: formatDate(line.heldTo) })}
      </span>
    ) : null;
  const total = (line: Line) => (
    <>
      <Isolated>{formatRate(measure(line.whole, "mwr", real), language)}</Isolated>{" "}
      <EstimatedMark exactFrom={line.whole?.exact_from} />
      {line.heldTo && (
        <span aria-hidden="true" style={{ color: token("warn") }}>
          †
        </span>
      )}
    </>
  );
  const onOpen = (accountId: number) => (id: number) => {
    onSecurity({ id, accountId });
  };

  const accountLines: (Line & { id: number })[] = table.map((a) => ({
    id: a.accountId,
    key: `account-${String(a.accountId)}`,
    name: <Isolated>{names.get(a.accountId) ?? String(a.accountId)}</Isolated>,
    whole: a.whole,
    years: a.byYear,
    heldTo: a.valuedTo,
    estimatedTo: a.estimate?.to ?? null,
  }));

  const wideRow = (line: Line, level: 0 | 1, toggleCell: ReactNode) => (
    <tr
      key={line.key}
      style={{
        borderTop: `1px solid ${token("soft")}`,
        background: level ? token("sub-row") : "transparent",
      }}
    >
      <th
        scope="row"
        style={{
          textAlign: "start",
          fontWeight: level ? 400 : 500,
          padding: "10px 20px",
          paddingInlineStart: level ? 60 : 20,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          {toggleCell ?? <span style={{ width: 32, flex: "none" }} />}
          <span style={{ display: "flex", flexDirection: "column", alignItems: "flex-start" }}>
            {line.name}
            {heldNote(line)}
          </span>
        </div>
      </th>
      <td style={{ padding: "10px 12px", fontWeight: 600 }}>{total(line)}</td>
      <RiskCells row={line.whole} real={real} />
      {columns.map((y) => (
        <td key={y} style={{ padding: 6 }}>
          <Cell
            rate={measure(line.years.get(y), "mwr", real)}
            exactFrom={line.years.get(y)?.exact_from}
          />
        </td>
      ))}
    </tr>
  );

  const card = (line: Line, level: 0 | 1, toggleCell: ReactNode) => (
    <li
      key={line.key}
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "12px 8px",
        paddingInlineStart: level ? 32 : 8,
        display: "flex",
        flexDirection: "column",
        gap: 8,
        background: level ? token("sub-row") : "transparent",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        {toggleCell}
        <span
          style={{
            flex: 1,
            minWidth: 0,
            fontWeight: level ? 400 : 500,
            display: "flex",
            flexDirection: "column",
          }}
        >
          {line.name}
          {heldNote(line)}
        </span>
        <span style={{ display: "flex", flexDirection: "column", alignItems: "flex-end" }}>
          <b>{total(line)}</b>
          <span style={{ fontSize: 12, color: token("muted") }}>{allLabel}</span>
        </span>
      </div>
      <RiskLine row={line.whole} real={real} />
      <div
        dir="ltr"
        style={{
          display: "grid",
          gridTemplateColumns: `repeat(${String(Math.min(5, Math.max(1, years.length)))}, minmax(0, 1fr))`,
          gap: 4,
        }}
      >
        {years.map((y) => (
          <Cell
            key={y}
            rate={measure(line.years.get(y), "mwr", real)}
            exactFrom={line.years.get(y)?.exact_from}
            label={`'${String(y).slice(2)}${partial.has(y) ? "*" : ""}`}
          />
        ))}
      </div>
    </li>
  );

  return (
    <Card fb="accounts-table" padding="20px 8px 12px" aria-labelledby="returns-by-account">
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "center",
          gap: "4px 12px",
          padding: "0 20px",
        }}
      >
        <CardTitle id="returns-by-account">{t("returns.byAccount")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("returns.byAccountNote")}
        </Text>
      </div>
      {phone ? (
        <ul style={{ listStyle: "none", margin: 0, padding: "0 8px" }}>
          {accountLines.map((line) => [
            card(line, 0, toggleButton(line.id, names.get(line.id) ?? "", 44)),
            open.has(line.id) ? (
              <SecurityLines
                key={`${line.key}-securities`}
                accountId={line.id}
                lens={lens}
                start={start}
                onOpen={onOpen(line.id)}
                render={(lines) => lines.map((l) => card(l, 1, null))}
                state={(node) => <li style={{ padding: 8 }}>{node}</li>}
              />
            ) : null,
          ])}
        </ul>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 15, minWidth: 860 }}>
            <thead>
              <tr style={{ color: token("muted"), fontSize: 13 }}>
                <th
                  scope="col"
                  style={{ textAlign: "start", fontWeight: 500, padding: "8px 20px" }}
                >
                  {t("returns.colAccount")}
                </th>
                <th
                  scope="col"
                  style={{ textAlign: "start", fontWeight: 500, padding: "8px 12px" }}
                >
                  {allLabel}
                </th>
                {riskColumns.map((c) => (
                  <th
                    key={c.key}
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding: "8px 12px" }}
                  >
                    {c.label}
                  </th>
                ))}
                {columns.map((y) => (
                  <th
                    key={y}
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding: "8px 12px" }}
                  >
                    {y}
                    {partial.has(y) ? "*" : ""}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {accountLines.map((line) => [
                wideRow(line, 0, toggleButton(line.id, names.get(line.id) ?? "", 32)),
                open.has(line.id) ? (
                  <SecurityLines
                    key={`${line.key}-securities`}
                    accountId={line.id}
                    lens={lens}
                    start={start}
                    onOpen={onOpen(line.id)}
                    render={(lines) => lines.map((l) => wideRow(l, 1, null))}
                    state={(node) => (
                      <tr>
                        <td
                          colSpan={2 + riskColumns.length + columns.length}
                          style={{ padding: 8 }}
                        >
                          {node}
                        </td>
                      </tr>
                    )}
                  />
                ) : null,
              ])}
            </tbody>
          </table>
        </div>
      )}
      <Text fz={13} c={token("muted")} px={20}>
        {partial.size > 0 && t("returns.partialFoot")}{" "}
        {open.size > 0 && t("returns.securitiesNote")}
      </Text>
      {latestExactFrom(returns.estimated_history) !== null && (
        <Stack gap={2} px={20}>
          <EstimatedNote history={returns.estimated_history} />
        </Stack>
      )}
      {accountLines.some((l) => l.estimatedTo) && (
        <Text fz={13} c={token("muted")} px={20}>
          {t("analytics.estimatedFoot")}
        </Text>
      )}
      {accountLines.some((l) => l.heldTo && !l.estimatedTo) && (
        <Text fz={13} c={token("muted")} px={20}>
          {t("analytics.heldFoot")}{" "}
          <Anchor href="#/data" c={token("link")} fz={13} fw={600}>
            {t("analytics.toData")}
          </Anchor>
        </Text>
      )}
      <SecurityDrawer
        security={drawer}
        lens={lens}
        real={real}
        start={start}
        accountName={drawer ? (names.get(drawer.accountId) ?? "") : ""}
        onClose={() => {
          onSecurity(null);
        }}
      />
    </Card>
  );
}
