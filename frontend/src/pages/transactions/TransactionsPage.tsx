import { Anchor, Box, Skeleton, Stack, Text, UnstyledButton } from "@mantine/core";
import { useDebouncedValue, useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatNumber } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { Icon } from "../../shell/icons";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { useAccounts, useSecurities } from "../dataPage/dataApi";
import { ActionButton, Note } from "../dataPage/ui";
import { PageTitle, PortfolioGate } from "../Page";
import {
  activeFilters,
  badRange,
  type Filters,
  NO_FILTERS,
  type Order,
  PAGE_SIZE,
  todayIso,
  toQuery,
} from "./filters";
import { ClearAll, FiltersPanel } from "./FiltersPanel";
import { type ListContext, TransactionCards, TransactionTable } from "./TransactionList";
import { type TransactionPage, useHeldFiles, useTransactions } from "./txApi";

// Transactions (User interface: Transactions): every committed row, filtered, with the totals
// of the matching rows from the API (the page never sums money itself). Held files' rows aren't
// committed, so they aren't here; a banner says how many wait on the Data page.

const SEARCH_DELAY_MS = 300;

function HeldBanner() {
  const { t } = useTranslation();
  const { files, rows } = useHeldFiles();
  if (files === 0) return null;
  return (
    <Box
      role="status"
      data-fb="held-banner"
      style={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: "8px 14px",
        background: token("warn-soft"),
        color: token("warn"),
        borderRadius: 16,
        padding: "12px 16px",
        fontSize: 14,
      }}
    >
      <span style={{ flex: "1 1 240px" }}>{t("transactions.held", { count: files, rows })}</span>
      <Anchor
        href="#/data"
        c={token("warn")}
        fw={600}
        style={{ display: "inline-flex", alignItems: "center", minHeight: 36 }}
      >
        {t("transactions.toQuestions")}
      </Anchor>
    </Box>
  );
}

function Totals({ page, phone }: { page: TransactionPage; phone: boolean }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (value: string) => formatMoney(value, "ILS", language);
  const { totals } = page;
  const unvalued = (
    <>
      {totals.unvalued > 0 && (
        <Text fz={13} c={token("warn")}>
          {t("transactions.sums.unvalued", { count: totals.unvalued })}
        </Text>
      )}
      {totals.approximate > 0 && (
        <Text fz={13} c={token("muted")}>
          {t("transactions.sums.approximate", { count: totals.approximate })}
        </Text>
      )}
    </>
  );
  if (phone)
    return (
      <Stack gap={4}>
        <Text
          fz={14}
          fw={500}
          style={{ background: token("card"), borderRadius: 14, padding: "10px 14px" }}
        >
          {t("transactions.sums.line", {
            count: page.total,
            into: money(totals.into),
            out: money(totals.out_of),
            costs: money(totals.costs),
          })}
        </Text>
        {unvalued}
      </Stack>
    );
  const cards = [
    { key: "count", value: formatNumber(String(page.total), language) },
    { key: "into", value: money(totals.into) },
    { key: "outOf", value: money(totals.out_of) },
    { key: "costs", value: money(totals.costs) },
  ];
  return (
    <Stack gap={6}>
      <Box
        component="section"
        data-fb="totals"
        aria-label={t("transactions.sums.label")}
        style={{ display: "flex", flexWrap: "wrap", gap: 12 }}
      >
        {cards.map((c) => (
          <Box
            key={c.key}
            style={{
              flex: "1 1 120px",
              minWidth: 0,
              background: token("card"),
              borderRadius: 16,
              padding: "14px 16px",
              display: "flex",
              flexDirection: "column",
              gap: 2,
            }}
          >
            <span style={{ fontSize: 13, color: token("muted") }}>
              {t(`transactions.sums.${c.key}`)}
            </span>
            <span style={{ fontSize: 22, fontWeight: 700 }}>
              <bdi>{c.value}</bdi>
            </span>
            <span style={{ fontSize: 12, color: token("muted") }}>
              {t("transactions.sums.note")}
            </span>
          </Box>
        ))}
      </Box>
      {unvalued}
    </Stack>
  );
}

function Legend({ phone }: { phone: boolean }) {
  const { t } = useTranslation();
  const chip = (key: string, fg: "flow-in" | "flow-out", bg: "flow-in-soft" | "flow-out-soft") => (
    <span
      style={{
        fontSize: 12,
        padding: "2px 8px",
        borderRadius: 999,
        background: token(bg),
        color: token(fg),
      }}
    >
      {t(`transactions.badges.${key}`)}
    </span>
  );
  const body = (
    <p
      style={{
        margin: 0,
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: "6px 10px",
        fontSize: 13,
        color: token("muted"),
      }}
    >
      {chip("into", "flow-in", "flow-in-soft")}
      {chip("outOf", "flow-out", "flow-out-soft")}
      {chip("fromBank", "flow-in", "flow-in-soft")}
      <span style={{ flex: "1 1 260px" }}>{t("transactions.legend")}</span>
    </p>
  );
  if (!phone) return body;
  return (
    <details style={{ fontSize: 13, color: token("muted") }}>
      <summary
        style={{
          cursor: "pointer",
          minHeight: 32,
          display: "flex",
          alignItems: "center",
          color: token("link"),
        }}
      >
        {t("transactions.legendQ")}
      </summary>
      {body}
    </details>
  );
}

function Pager({
  page,
  total,
  onPage,
}: {
  page: number;
  total: number;
  onPage: (page: number) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const last = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const n = (value: number) => formatNumber(String(value), language);
  return (
    <Box
      component="nav"
      data-fb="pager"
      aria-label={t("transactions.pager")}
      style={{
        display: "flex",
        flexWrap: "wrap",
        justifyContent: "space-between",
        alignItems: "center",
        gap: 10,
        padding: "12px 18px 0",
        fontSize: 14,
        color: token("muted"),
      }}
    >
      <span>
        {t("transactions.page", {
          from: n((page - 1) * PAGE_SIZE + 1),
          to: n(Math.min(total, page * PAGE_SIZE)),
          total: n(total),
        })}
      </span>
      <Box style={{ display: "flex", gap: 8 }}>
        <ActionButton
          disabled={page <= 1}
          onClick={() => {
            onPage(page - 1);
          }}
        >
          {t("transactions.prev")}
        </ActionButton>
        <ActionButton
          disabled={page >= last}
          onClick={() => {
            onPage(page + 1);
          }}
        >
          {t("transactions.next")}
        </ActionButton>
      </Box>
    </Box>
  );
}

function TransactionsBody() {
  const { t } = useTranslation();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const today = useMemo(() => todayIso(), []);
  const [filters, setFilters] = useState<Filters>(NO_FILTERS);
  const [order, setOrder] = useState<Order>("desc");
  const [page, setPage] = useState(1);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [open, setOpen] = useState<Set<number>>(new Set());
  const [q] = useDebouncedValue(filters.q, SEARCH_DELAY_MS);

  const accounts = useAccounts();
  const securities = useSecurities();
  const invalid = badRange(filters);
  const query = toQuery({ ...filters, q }, today, order, page);
  const tx = useTransactions(query, !invalid);

  const accountMap = useMemo(
    () => new Map((accounts.data ?? []).map((a) => [a.id, a])),
    [accounts.data],
  );
  const securityMap = useMemo(
    () => new Map((securities.data ?? []).map((s) => [s.id, s])),
    [securities.data],
  );
  const active = activeFilters(filters).length;
  const stale = tx.isPlaceholderData && !invalid;

  const change = (next: Filters) => {
    setFilters(next);
    setPage(1);
  };
  const ctx: ListContext = {
    accounts: accountMap,
    securities: securityMap,
    open,
    onToggle: (id) => {
      setOpen((prev) => {
        const next = new Set(prev);
        if (next.has(id)) next.delete(id);
        else next.add(id);
        return next;
      });
    },
  };
  const sort = () => {
    setOrder(order === "desc" ? "asc" : "desc");
    setPage(1);
  };

  let list: ReactNode;
  if (invalid)
    list = (
      <Box p={12}>
        <Note tone="warn" role="alert">
          {t("transactions.badRange")}
        </Note>
      </Box>
    );
  else if (tx.isPending || accounts.isPending || securities.isPending)
    list = (
      <Stack gap={8} p={12} aria-label={t("app.loading")}>
        {[0, 1, 2, 3, 4].map((i) => (
          <Skeleton key={i} h={44} />
        ))}
      </Stack>
    );
  else if (tx.isError || accounts.isError || securities.isError)
    list = (
      <Box p={12}>
        <Note tone="loss" role="alert">
          {t("errors.load")}{" "}
          <UnstyledButton
            onClick={() => {
              void tx.refetch();
              void accounts.refetch();
              void securities.refetch();
            }}
            style={{ color: token("link"), textDecoration: "underline", fontSize: 14 }}
          >
            {t("errors.retry")}
          </UnstyledButton>
        </Note>
      </Box>
    );
  else if (tx.data.total === 0)
    list =
      active > 0 ? (
        <Stack gap={8} align="center" p="28px 20px" c={token("muted")}>
          <span>{t("transactions.empty")}</span>
          <ClearAll
            onClear={() => {
              change(NO_FILTERS);
            }}
          />
        </Stack>
      ) : (
        <Stack gap={8} align="center" p="28px 20px" c={token("muted")}>
          <span>{t("transactions.emptyAll")}</span>
          <Anchor href="#/data" c={token("link")}>
            {t("transactions.toData")}
          </Anchor>
        </Stack>
      );
  else {
    const rows = tx.data.items;
    list = (
      <>
        {phone ? (
          <TransactionCards rows={rows} ctx={ctx} order={order} onSort={sort} />
        ) : (
          <TransactionTable rows={rows} ctx={ctx} order={order} onSort={sort} />
        )}
        <Pager page={page} total={tx.data.total} onPage={setPage} />
      </>
    );
  }

  return (
    <Stack gap={16} data-fb="transactions">
      <Box
        style={{
          display: "flex",
          flexWrap: "wrap",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 12,
        }}
      >
        <PageTitle>{t("transactions.title")}</PageTitle>
        {phone && (
          <UnstyledButton
            aria-expanded={filtersOpen}
            aria-controls="tx-filters"
            onClick={() => {
              setFiltersOpen(!filtersOpen);
            }}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              minHeight: 44,
              padding: "0 14px",
              borderRadius: 12,
              border: `1px solid ${token("line")}`,
              background: token("card"),
              color: token("text"),
              fontSize: 14,
              fontWeight: 600,
            }}
          >
            <Icon name="filter" size={16} />
            {active > 0
              ? t("transactions.filterButtonCount", { count: active })
              : t("transactions.filterButton")}
          </UnstyledButton>
        )}
      </Box>
      <HeldBanner />
      {(!phone || filtersOpen) && (
        <FiltersPanel
          filters={filters}
          onChange={change}
          accounts={accountMap}
          securities={securityMap}
        />
      )}
      {/* The last results stay, dimmed, while the next filter's load. */}
      <Stack
        gap={16}
        aria-busy={stale}
        style={{ opacity: stale ? 0.55 : 1, transition: "opacity 120ms" }}
      >
        {tx.data && !invalid && <Totals page={tx.data} phone={phone} />}
        <Legend phone={phone} />
        <Box
          component="section"
          data-fb="transactions-list"
          aria-label={t("transactions.title")}
          style={{
            background: token("card"),
            borderRadius: 20,
            padding: "8px 0 12px",
            minWidth: 0,
          }}
        >
          {list}
        </Box>
      </Stack>
    </Stack>
  );
}

export function TransactionsPage() {
  const { t } = useTranslation();
  const { current } = usePortfolio();
  // Keyed by the portfolio: nothing shown (rows, filters, the last page kept while the next
  // loads) carries over to another portfolio.
  if (current) return <TransactionsBody key={current.id} />;
  return (
    <Stack gap={16} data-fb="transactions">
      <PageTitle>{t("transactions.title")}</PageTitle>
      <PortfolioGate>{null}</PortfolioGate>
    </Stack>
  );
}
