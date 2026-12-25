import { Box, Table, UnstyledButton, VisuallyHidden } from "@mantine/core";
import { type ReactNode, useId, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatNumber } from "../../lib/format";
import { Icon } from "../../shell/icons";
import { token } from "../../theme/theme";
import type { Account, Security } from "../dataPage/dataApi";
import { decimalsOf, isZero, kindLabel, type Order } from "./filters";
import { badges, langOf, why } from "./rowView";
import type { Transaction } from "./txApi";

// The rows: a dense table on a desktop, cards on a phone. Each row opens to the raw row as the
// report had it and how it counts in returns.

export interface ListContext {
  accounts: Map<number, Account>;
  securities: Map<number, Security>;
  open: Set<number>;
  onToggle: (id: number) => void;
}

function useCells(row: Transaction, ctx: ListContext) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const account = ctx.accounts.get(row.account_id);
  const outside = account?.cash_model === "outside";
  const money = (value: string, currency: string) =>
    formatMoney(value, currency, language, { amount: "single" });
  const kind = t(kindLabel(row.property_item ?? row.type));
  const type = row.cost_kind
    ? `${kind} · ${t(`realEstate.form.costKinds.${row.cost_kind}`)}`
    : row.paid_by
      ? `${kind} · ${t(`realEstate.form.paidByRow.${row.paid_by}`)}`
      : kind;
  const date = formatDate(row.value_date);
  const isOpen = ctx.open.has(row.id);
  return {
    date,
    account: account?.display_name ?? "",
    type,
    security: row.security_id === null ? "" : (ctx.securities.get(row.security_id)?.name ?? ""),
    quantity:
      row.quantity === null ? "" : formatNumber(row.quantity, language, decimalsOf(row.quantity)),
    amount: money(row.amount_ccy, row.currency),
    ils: row.amount_in_ils === null ? "—" : money(row.amount_in_ils, "ILS"),
    foreign: row.currency !== "ILS",
    badges: badges(row, outside),
    outside,
    isOpen,
    toggleLabel: t(isOpen ? "transactions.close" : "transactions.open", { date, type }),
    money,
  };
}

/** The badges, each a button: a tap or key press shows its explanation below (never a hover). */
function Badges({ row, ctx }: { row: Transaction; ctx: ListContext }) {
  const { t } = useTranslation();
  const { badges: list } = useCells(row, ctx);
  const [shown, setShown] = useState<string | null>(null);
  const id = useId();
  const current = list.find((b) => b.kind === shown);
  return (
    <>
      {list.map((b) => (
        <UnstyledButton
          key={b.kind}
          aria-expanded={shown === b.kind}
          aria-controls={shown === b.kind ? id : undefined}
          onClick={() => {
            setShown(shown === b.kind ? null : b.kind);
          }}
          style={{
            fontSize: 12,
            padding: "2px 8px",
            borderRadius: 999,
            background: token(b.bg),
            color: token(b.fg),
            whiteSpace: "nowrap",
          }}
        >
          {t(`transactions.badges.${b.kind}`)}
        </UnstyledButton>
      ))}
      {current && (
        <span
          id={id}
          style={{
            flexBasis: "100%",
            fontSize: 12,
            background: token("soft"),
            borderRadius: 8,
            padding: "6px 10px",
          }}
        >
          {t(current.tip)}
        </span>
      )}
    </>
  );
}

function Raw({ text }: { text: string }) {
  return <span lang={langOf(text)}>{text}</span>;
}

/** The raw row as the report had it, and how it counts in returns. */
function Details({ row, ctx, wide }: { row: Transaction; ctx: ListContext; wide: boolean }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { money, outside } = useCells(row, ctx);
  const facts: { key: string; label: string; value: ReactNode }[] = [];
  const add = (key: string, value: ReactNode) => {
    facts.push({ key, label: t(`transactions.detail.${key}`), value });
  };
  add(
    "raw",
    <>
      <Raw text={row.raw_action} />
      {row.raw_description && (
        <>
          {" · "}
          <Raw text={row.raw_description} />
        </>
      )}
    </>,
  );
  add(
    "source",
    t(
      row.corrected
        ? "transactions.detail.correctionSource"
        : row.manual
          ? "transactions.detail.manualSource"
          : "transactions.detail.official",
    ),
  );
  if (row.file_name !== null) add("file", <Raw text={row.file_name} />);
  if (row.trade_date && row.trade_date !== row.value_date)
    add("tradeDate", <bdi>{formatDate(row.trade_date)}</bdi>);
  if (row.counts_on) add("countsOn", <bdi>{formatDate(row.counts_on)}</bdi>);
  if (row.price !== null)
    add(
      "price",
      <bdi>
        {row.price_unit === "agorot"
          ? t("transactions.detail.priceAgorot", {
              price: formatNumber(row.price, language, decimalsOf(row.price)),
            })
          : money(row.price, row.currency)}
      </bdi>,
    );
  if (!isZero(row.commission)) add("commission", <bdi>{money(row.commission, row.currency)}</bdi>);
  if (!isZero(row.custody_fee))
    add("custodyFee", <bdi>{money(row.custody_fee, row.currency)}</bdi>);
  if (!isZero(row.tax_il)) add("taxIl", <bdi>{money(row.tax_il, row.currency)}</bdi>);
  if (!isZero(row.tax_foreign))
    add("taxForeign", <bdi>{money(row.tax_foreign, row.currency)}</bdi>);
  if (row.fx_rate !== null)
    add("fx", <bdi>{formatNumber(row.fx_rate, language, decimalsOf(row.fx_rate, 6))}</bdi>);
  if (row.notes) add("notes", <Raw text={row.notes} />);
  let counts: ReactNode;
  if (!row.direction) counts = t("transactions.detail.countsNothing");
  else if (row.flow_ils === null) counts = t("transactions.detail.countsUnknown");
  else
    counts = (
      <>
        {t(
          row.direction === "in" ? "transactions.detail.countsIn" : "transactions.detail.countsOut",
          {
            amount: money(row.flow_ils, "ILS"),
          },
        )}
      </>
    );
  add("counts", counts);

  return (
    <Box style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <dl
        style={{
          margin: 0,
          display: wide ? "grid" : "flex",
          flexDirection: "column",
          gridTemplateColumns: "repeat(auto-fill, minmax(200px, 1fr))",
          gap: wide ? "10px 20px" : 6,
          fontSize: 13,
        }}
      >
        {facts.map((f) => (
          <div
            key={f.key}
            style={
              wide
                ? { display: "flex", flexDirection: "column", gap: 2 }
                : { display: "flex", justifyContent: "space-between", gap: 12 }
            }
          >
            <dt style={{ color: token("muted") }}>{f.label}</dt>
            <dd style={{ margin: 0, textAlign: wide ? "start" : "end", overflowWrap: "anywhere" }}>
              {f.value}
            </dd>
          </div>
        ))}
      </dl>
      <p style={{ margin: 0, fontSize: 13, color: token("muted") }}>
        {row.paired && row.crosses_groups
          ? t("transactions.why.crossGroup", {
              from: t(`analytics.groups.${row.crosses_groups.from_group}`),
              to: t(`analytics.groups.${row.crosses_groups.to_group}`),
            })
          : t(`transactions.why.${why(row, outside)}`)}
      </p>
    </Box>
  );
}

function Chevron({ open }: { open: boolean }) {
  return (
    <span style={{ display: "inline-flex", transform: open ? "rotate(180deg)" : undefined }}>
      <Icon name="chevron" size={14} />
    </span>
  );
}

function TableRow({ row, ctx }: { row: Transaction; ctx: ListContext }) {
  const c = useCells(row, ctx);
  const cell = { padding: 8 } as const;
  const number = { ...cell, textAlign: "end", whiteSpace: "nowrap" } as const;
  return (
    <>
      <Table.Tr style={{ borderTop: `1px solid ${token("soft")}` }}>
        <Table.Td style={{ padding: "4px 0", textAlign: "center" }}>
          <UnstyledButton
            aria-expanded={c.isOpen}
            aria-label={c.toggleLabel}
            onClick={() => {
              ctx.onToggle(row.id);
            }}
            style={{
              width: 32,
              height: 32,
              borderRadius: 8,
              color: token("muted"),
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
            }}
          >
            <Chevron open={c.isOpen} />
          </UnstyledButton>
        </Table.Td>
        <Table.Td style={{ ...cell, whiteSpace: "nowrap" }}>
          <bdi>{c.date}</bdi>
        </Table.Td>
        <Table.Td style={cell}>{c.account}</Table.Td>
        <Table.Td style={cell}>
          <Box style={{ display: "flex", flexDirection: "column", gap: 1 }}>
            <span>{c.type}</span>
            <span style={{ fontSize: 12, color: token("muted") }}>
              <Raw text={row.raw_action} />
            </span>
          </Box>
        </Table.Td>
        <Table.Td style={cell}>{c.security && <Raw text={c.security} />}</Table.Td>
        <Table.Td style={number}>
          <bdi>{c.quantity}</bdi>
        </Table.Td>
        <Table.Td style={number}>
          <bdi>{c.amount}</bdi>
        </Table.Td>
        <Table.Td style={{ ...number, fontWeight: 500 }}>
          <bdi>{c.ils}</bdi>
        </Table.Td>
        <Table.Td style={{ paddingBlock: 8, paddingInline: "8px 12px" }}>
          <Box style={{ display: "flex", flexWrap: "wrap", gap: 4, alignItems: "center" }}>
            <Badges row={row} ctx={ctx} />
          </Box>
        </Table.Td>
      </Table.Tr>
      {c.isOpen && (
        <Table.Tr style={{ background: token("detail") }}>
          <Table.Td />
          <Table.Td colSpan={8} style={{ paddingBlock: "10px 14px", paddingInline: "8px 12px" }}>
            <Details row={row} ctx={ctx} wide />
          </Table.Td>
        </Table.Tr>
      )}
    </>
  );
}

export function TransactionTable({
  rows,
  ctx,
  order,
  onSort,
}: {
  rows: Transaction[];
  ctx: ListContext;
  order: Order;
  onSort: () => void;
}) {
  const { t } = useTranslation();
  const head = { textAlign: "start", fontWeight: 500, padding: "6px 8px" } as const;
  return (
    <Box style={{ overflowX: "auto" }} data-fb="transactions-table">
      <Table fz={14} style={{ minWidth: 980 }} withRowBorders={false}>
        <Table.Thead>
          <Table.Tr style={{ color: token("muted"), fontSize: 12 }}>
            <Table.Th style={{ width: 36, padding: "10px 0" }}>
              <VisuallyHidden>{t("transactions.columns.details")}</VisuallyHidden>
            </Table.Th>
            <Table.Th aria-sort={order === "desc" ? "descending" : "ascending"} style={head}>
              <UnstyledButton
                onClick={onSort}
                style={{
                  color: token("muted"),
                  padding: "4px 0",
                  fontSize: 12,
                  fontWeight: 600,
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 4,
                }}
              >
                {t("transactions.columns.date")}
                <Chevron open={order === "asc"} />
              </UnstyledButton>
            </Table.Th>
            <Table.Th style={head}>{t("transactions.columns.account")}</Table.Th>
            <Table.Th style={head}>{t("transactions.columns.type")}</Table.Th>
            <Table.Th style={head}>{t("transactions.columns.security")}</Table.Th>
            <Table.Th style={{ ...head, textAlign: "end" }}>
              {t("transactions.columns.quantity")}
            </Table.Th>
            <Table.Th style={{ ...head, textAlign: "end" }}>
              {t("transactions.columns.amount")}
            </Table.Th>
            <Table.Th style={{ ...head, textAlign: "end" }}>
              {t("transactions.columns.ils")}
            </Table.Th>
            <Table.Th style={{ ...head, paddingBlock: 6, paddingInline: "8px 12px" }}>
              {t("transactions.columns.flags")}
            </Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((row) => (
            <TableRow key={row.id} row={row} ctx={ctx} />
          ))}
        </Table.Tbody>
      </Table>
    </Box>
  );
}

function Card({ row, ctx }: { row: Transaction; ctx: ListContext }) {
  const { t } = useTranslation();
  const c = useCells(row, ctx);
  return (
    <li
      style={{
        border: `1px solid ${token("soft")}`,
        borderRadius: 14,
        padding: "12px 12px 8px",
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <Box
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: 10,
        }}
      >
        <Box style={{ display: "flex", flexDirection: "column", gap: 1, minWidth: 0 }}>
          <span style={{ fontWeight: 600 }}>{c.type}</span>
          <span style={{ fontSize: 13, color: token("muted") }}>
            {c.account} · <bdi>{c.date}</bdi>
          </span>
          <span style={{ fontSize: 12, color: token("muted") }}>
            <Raw text={row.raw_action} />
          </span>
        </Box>
        <Box
          style={{
            display: "flex",
            flexDirection: "column",
            alignItems: "flex-end",
            gap: 1,
            flex: "none",
          }}
        >
          <bdi style={{ fontWeight: 600 }}>{c.foreign ? c.amount : c.ils}</bdi>
          {c.foreign && <bdi style={{ fontSize: 12, color: token("muted") }}>{c.ils}</bdi>}
        </Box>
      </Box>
      {c.security && (
        <span style={{ fontSize: 13 }}>
          <Raw text={c.security} />
          {c.quantity && (
            <>
              {" · "}
              <bdi>{c.quantity}</bdi>
            </>
          )}
        </span>
      )}
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
        <Badges row={row} ctx={ctx} />
        <UnstyledButton
          aria-expanded={c.isOpen}
          aria-label={c.toggleLabel}
          onClick={() => {
            ctx.onToggle(row.id);
          }}
          style={{
            marginInlineStart: "auto",
            color: token("link"),
            minHeight: 44,
            padding: "0 4px",
            fontSize: 13,
          }}
        >
          {t(c.isOpen ? "transactions.less" : "transactions.more")}
        </UnstyledButton>
      </Box>
      {c.isOpen && (
        <Box style={{ borderTop: `1px solid ${token("soft")}`, paddingTop: 8 }}>
          <Details row={row} ctx={ctx} wide={false} />
        </Box>
      )}
    </li>
  );
}

export function TransactionCards({
  rows,
  ctx,
  order,
  onSort,
}: {
  rows: Transaction[];
  ctx: ListContext;
  order: Order;
  onSort: () => void;
}) {
  const { t } = useTranslation();
  return (
    <>
      <Box style={{ display: "flex", justifyContent: "flex-end", padding: "4px 12px 8px" }}>
        <UnstyledButton
          onClick={onSort}
          style={{ color: token("link"), minHeight: 44, fontSize: 13, padding: "0 4px" }}
        >
          {t(order === "desc" ? "transactions.sortNewest" : "transactions.sortOldest")}
        </UnstyledButton>
      </Box>
      <ul
        style={{
          listStyle: "none",
          margin: 0,
          padding: "0 10px",
          display: "flex",
          flexDirection: "column",
          gap: 8,
        }}
      >
        {rows.map((row) => (
          <Card key={row.id} row={row} ctx={ctx} />
        ))}
      </ul>
    </>
  );
}
