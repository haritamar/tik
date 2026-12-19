import { Box, Checkbox, NativeSelect, TextInput, UnstyledButton } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { formatDate } from "../../lib/format";
import { Icon } from "../../shell/icons";
import { token } from "../../theme/theme";
import type { Account, Security } from "../dataPage/dataApi";
import {
  activeFilters,
  badRange,
  type ChipKind,
  type Filters,
  kindLabel,
  NO_FILTERS,
  PRESETS,
  PROPERTY_ITEMS,
  type RowKind,
  TYPES,
  withoutFilter,
} from "./filters";

// Search, account, type, security, period and "only money into or out of the portfolio",
// with a removable chip for each filter in effect.

const ALL = "all";

/** What a chip says for one filter in effect. */
export function useChipLabel(
  accounts: Map<number, Account>,
  securities: Map<number, Security>,
): (filters: Filters, kind: ChipKind) => string {
  const { t } = useTranslation();
  return (filters, kind) => {
    switch (kind) {
      case "q":
        return t("transactions.chip.search", { text: filters.q.trim() });
      case "account":
        return accounts.get(filters.accountId ?? -1)?.display_name ?? "";
      case "type":
        return t(kindLabel(filters.type ?? "UNKNOWN"));
      case "security":
        return securities.get(filters.securityId ?? -1)?.name ?? "";
      case "preset":
        return t(`transactions.presets.${filters.preset}`);
      case "from":
        return t("transactions.chip.from", { date: formatDate(filters.from) });
      case "to":
        return t("transactions.chip.to", { date: formatDate(filters.to) });
      case "external":
        return t("transactions.externalOnly");
    }
  };
}

const field = { flex: "1 1 150px", minWidth: 0 } as const;

export function FiltersPanel({
  filters,
  onChange,
  accounts,
  securities,
}: {
  filters: Filters;
  onChange: (filters: Filters) => void;
  accounts: Map<number, Account>;
  securities: Map<number, Security>;
}) {
  const { t } = useTranslation();
  const chipLabel = useChipLabel(accounts, securities);
  const active = activeFilters(filters);
  const set = (patch: Partial<Filters>) => {
    onChange({ ...filters, ...patch });
  };
  const propertyRows = [...accounts.values()].some(
    (a) => a.account_kind === "property" && a.has_transactions,
  );
  const idOf = (value: string) => (value === ALL ? null : Number(value));

  return (
    <Box
      component="section"
      id="tx-filters"
      data-fb="filters"
      aria-label={t("transactions.filters")}
      style={{
        background: token("card"),
        borderRadius: 20,
        padding: "16px 18px",
        display: "flex",
        flexDirection: "column",
        gap: 12,
      }}
    >
      <Box style={{ display: "flex", flexWrap: "wrap", gap: "10px 12px", alignItems: "flex-end" }}>
        <TextInput
          type="search"
          label={t("transactions.search")}
          placeholder={t("transactions.searchHint")}
          value={filters.q}
          onChange={(e) => {
            set({ q: e.currentTarget.value });
          }}
          style={{ flex: "2 1 220px", minWidth: 0 }}
        />
        <NativeSelect
          label={t("transactions.account")}
          value={filters.accountId === null ? ALL : String(filters.accountId)}
          onChange={(e) => {
            set({ accountId: idOf(e.currentTarget.value) });
          }}
          data={[
            { value: ALL, label: t("transactions.allAccounts") },
            // A property is offered once a file gave it rows.
            ...[...accounts.values()]
              .filter((a) => a.account_kind !== "property" || a.has_transactions)
              .map((a) => ({ value: String(a.id), label: a.display_name })),
          ]}
          style={field}
        />
        <NativeSelect
          label={t("transactions.type")}
          value={filters.type ?? ALL}
          onChange={(e) => {
            const value = e.currentTarget.value;
            set({ type: value === ALL ? null : (value as RowKind) });
          }}
          data={[
            { value: ALL, label: t("transactions.allTypes") },
            ...TYPES.map((type) => ({ value: type, label: t(kindLabel(type)) })),
            ...(propertyRows
              ? [
                  {
                    group: t("data.propertyItems.group"),
                    items: PROPERTY_ITEMS.map((i) => ({ value: i, label: t(kindLabel(i)) })),
                  },
                ]
              : []),
          ]}
          style={field}
        />
        <NativeSelect
          label={t("transactions.security")}
          value={filters.securityId === null ? ALL : String(filters.securityId)}
          onChange={(e) => {
            set({ securityId: idOf(e.currentTarget.value) });
          }}
          data={[
            { value: ALL, label: t("transactions.allSecurities") },
            ...[...securities.values()]
              .sort((a, b) => a.name.localeCompare(b.name))
              .map((s) => ({ value: String(s.id), label: s.name })),
          ]}
          style={field}
        />
      </Box>

      <Box style={{ display: "flex", flexWrap: "wrap", gap: "10px 12px", alignItems: "flex-end" }}>
        <Box
          role="group"
          aria-labelledby="tx-period"
          style={{ display: "flex", flexDirection: "column", gap: 4 }}
        >
          <span id="tx-period" style={{ fontSize: 14, fontWeight: 500 }}>
            {t("transactions.period")}
          </span>
          <Box
            style={{
              display: "flex",
              flexWrap: "wrap",
              gap: 4,
              background: token("soft"),
              padding: 4,
              borderRadius: 12,
            }}
          >
            {PRESETS.map((preset) => {
              const on = filters.preset === preset;
              return (
                <UnstyledButton
                  key={preset}
                  aria-pressed={on}
                  onClick={() => {
                    set({ preset });
                  }}
                  style={{
                    minHeight: 36,
                    padding: "6px 12px",
                    borderRadius: 9,
                    fontSize: 14,
                    background: on ? token("card") : "transparent",
                    color: on ? token("accent-text") : token("nav-text"),
                    fontWeight: on ? 600 : 400,
                  }}
                >
                  {t(`transactions.presets.${preset}`)}
                </UnstyledButton>
              );
            })}
          </Box>
        </Box>
        {filters.preset === "custom" && (
          <>
            <TextInput
              type="date"
              label={t("transactions.from")}
              value={filters.from}
              onChange={(e) => {
                set({ from: e.currentTarget.value });
              }}
              style={{ flex: "0 1 170px" }}
            />
            <TextInput
              type="date"
              label={t("transactions.to")}
              value={filters.to}
              onChange={(e) => {
                set({ to: e.currentTarget.value });
              }}
              error={badRange(filters) ? t("transactions.badRange") : undefined}
              style={{ flex: "0 1 170px" }}
            />
          </>
        )}
      </Box>

      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
        <Checkbox
          label={t("transactions.externalOnly")}
          checked={filters.external}
          onChange={(e) => {
            set({ external: e.currentTarget.checked });
          }}
          mih={36}
          styles={{ body: { alignItems: "center" } }}
          style={{ display: "flex", alignItems: "center", marginInlineEnd: 6 }}
        />
        {active.map((kind) => {
          const label = chipLabel(filters, kind);
          return (
            <UnstyledButton
              key={kind}
              aria-label={t("transactions.chip.remove", { label })}
              onClick={() => {
                onChange(withoutFilter(filters, kind));
              }}
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                borderRadius: 999,
                background: token("accent-soft"),
                color: token("accent-text"),
                minHeight: 32,
                padding: "6px 12px",
                fontSize: 13,
              }}
            >
              <bdi>{label}</bdi>
              <Icon name="close" size={14} />
            </UnstyledButton>
          );
        })}
        {active.length > 0 && (
          <ClearAll
            onClear={() => {
              onChange(NO_FILTERS);
            }}
          />
        )}
      </Box>
    </Box>
  );
}

export function ClearAll({ onClear }: { onClear: () => void }) {
  const { t } = useTranslation();
  return (
    <UnstyledButton
      onClick={onClear}
      style={{
        color: token("link"),
        textDecoration: "underline",
        fontSize: 13,
        minHeight: 32,
        padding: 6,
      }}
    >
      {t("transactions.clearAll")}
    </UnstyledButton>
  );
}
