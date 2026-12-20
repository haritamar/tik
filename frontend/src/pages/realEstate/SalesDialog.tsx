import { Anchor, Box, Checkbox, Group, Modal, Stack, Text, TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso } from "../../analytics/dates";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { ActionButton, Note } from "../dataPage/ui";
import { NadlanLink } from "./NadlanLink";
import { ChangeError } from "./PropertyForm";
import {
  amountOf,
  type Comparison,
  type Property,
  type PropertyValue,
  type Sale,
  type SalesIn,
  usePreviewSales,
  useSaveSales,
} from "./realEstateApi";

const FIELDS = ["date", "sqm", "price", "rooms", "floor", "share"] as const;
type Field = (typeof FIELDS)[number];
/** A sale as typed. `note` is only carried along: a sale read from a file can have one. */
type Row = Record<Field, string> & { key: number; note: string | null };

const PATTERNS = {
  rooms: /^\d{1,3}(\.\d{1,2})?$/,
  floor: /^(-\d|-1\d|[12]?\d{1,2})$/,
  share: /^(0?\.\d{1,6}|1(\.0{1,6})?)$/,
};

function rowOf(key: number, sale?: Sale): Row {
  return {
    key,
    date: sale?.date ?? "",
    sqm: sale?.area_sqm ?? "",
    price: sale?.price ?? "",
    rooms: sale?.rooms ?? "",
    floor: sale?.floor?.toString() ?? "",
    share: sale && sale.share !== "1" ? sale.share : "",
    note: sale?.note ?? null,
  };
}

const isBlank = (row: Row) => FIELDS.every((f) => row[f].trim() === "");

function isWrong(row: Row, field: Field): boolean {
  const text = row[field].trim();
  if (field === "date") return text === "";
  if (field === "sqm" || field === "price") return amountOf(text) === null;
  return text !== "" && !PATTERNS[field].test(text);
}

function saleOf(row: Row): SalesIn["sales"][number] {
  const share = row.share.trim();
  return {
    date: row.date,
    area_sqm: amountOf(row.sqm) ?? "",
    price: amountOf(row.price) ?? "",
    share: share === "" ? "1" : share.replace(/^\./, "0."),
    rooms: row.rooms.trim() || null,
    floor: row.floor.trim() === "" ? null : Number(row.floor),
    note: row.note,
  };
}

/** What the sales come to: the estimate, what is said of them, and what is asked. `numbers`: each
 * sale's number in the form. */
function Result({
  found,
  currency,
  numbers,
  agreed,
  onAgree,
}: {
  found: Comparison;
  currency: string;
  numbers: number[];
  agreed: ReadonlySet<string>;
  onAgree: (key: string, yes: boolean) => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (v: string | undefined) => formatMoney(v ?? "0", currency, language);
  const worded = (c: Comparison["checks"][number]) =>
    t(`realEstate.sales.checks.${c.code}`, {
      n: numbers[c.sale],
      other: c.other === null ? "" : numbers[c.other],
      perSqm: money(found.sales[c.sale]?.per_sqm),
      whole: money(found.sales[c.sale]?.whole),
    });
  const asked = found.checks.filter((c) => c.asks);
  return (
    <Stack gap={12} role="status" data-fb="sales-result">
      {found.amount !== null && found.low !== null && found.high !== null ? (
        <Stack gap={2}>
          <Text fz={14} c={token("muted")}>
            {t("realEstate.sales.estimate", { date: formatDate(found.day) })}
          </Text>
          <Text fz={26} fw={700}>
            <Isolated>{money(found.amount)}</Isolated>
          </Text>
          <Text fz={13} c={token("muted")}>
            {t("property.range", { low: money(found.low), high: money(found.high) })}
          </Text>
        </Stack>
      ) : (
        <Note tone="soft">{t("realEstate.sales.tooFew", { count: found.enough })}</Note>
      )}
      <Text fz={13} c={token("muted")}>
        {found.index_day
          ? t("realEstate.sales.brought", {
              date: formatDate(found.day),
              month: formatMonth(found.index_day),
            })
          : t(
              found.basis === "awaiting_index"
                ? "realEstate.sales.awaiting"
                : "realEstate.sales.notBrought",
            )}
      </Text>
      <ul style={{ margin: 0, paddingInlineStart: 18, fontSize: 14 }}>
        {found.sales.map((s, i) => (
          <li key={numbers[i]}>
            {t("realEstate.sales.perSqm", { n: numbers[i], amount: money(s.per_sqm) })}
          </li>
        ))}
      </ul>
      {found.checks
        .filter((c) => !c.asks)
        .map((c) => (
          <Note key={c.key} tone="soft">
            {worded(c)}
          </Note>
        ))}
      {asked.length > 0 && (
        <Stack gap={8} role="group" aria-label={t("realEstate.sales.ask")}>
          <Text fz={14} fw={600}>
            {t("realEstate.sales.ask")}
          </Text>
          {asked.map((c) => (
            <Checkbox
              key={c.key}
              label={worded(c)}
              checked={agreed.has(c.key)}
              onChange={(e) => {
                onAgree(c.key, e.currentTarget.checked);
              }}
            />
          ))}
        </Stack>
      )}
    </Stack>
  );
}

/**
 * Estimates a property from sales of similar homes: the sales as typed, then what tik makes of
 * them and asks about, then saving that estimate as a dated value. `value`: the earlier estimate
 * to correct.
 */
export function SalesDialog({
  property,
  value,
  onEdit,
  onClose,
}: {
  property: Property;
  value: PropertyValue | null;
  onEdit: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const preview = usePreviewSales(property.account_id);
  const save = useSaveSales(property.account_id);
  const [rows, setRows] = useState<Row[]>(() =>
    value?.sales ? value.sales.map((s, i) => rowOf(i, s)) : [0, 1, 2].map((i) => rowOf(i)),
  );
  const [nextKey, setNextKey] = useState(rows.length);
  const [agreed, setAgreed] = useState<ReadonlySet<string>>(new Set());
  const [tried, setTried] = useState(false);
  const symbol = property.currency === "ILS" ? "₪" : "$";
  const filled = rows.filter((r) => !isBlank(r));
  const numbers = filled.map((r) => rows.indexOf(r) + 1);
  const body: SalesIn = { sales: filled.map(saleOf), value_id: value?.id ?? null };
  const found = preview.data;
  const amount = found?.amount ?? null;
  const unanswered = found?.checks.some((c) => c.asks && !agreed.has(c.key)) ?? false;

  /** A change to the sales: what was made of them no longer holds. */
  function change(next: Row[]) {
    setRows(next);
    setAgreed(new Set());
    preview.reset();
    save.reset();
  }

  function check() {
    setTried(true);
    setAgreed(new Set());
    save.reset();
    if (filled.length === 0 || filled.some((r) => FIELDS.some((f) => isWrong(r, f)))) return;
    preview.mutate(body);
  }

  return (
    <Modal
      opened
      onClose={onClose}
      title={t("realEstate.sales.title", { name: property.name })}
      closeButtonProps={{ "aria-label": t("realEstate.values.close") }}
      size="lg"
      centered
    >
      <Stack gap={16}>
        <Text fz={14} c={token("muted")}>
          {t("realEstate.sales.note")}
        </Text>
        {property.nadlan_url ? (
          <Box>
            <NadlanLink url={property.nadlan_url} />
          </Box>
        ) : (
          // Opening the details leaves this form, so not once sales are typed.
          property.country === "IL" &&
          filled.length === 0 && (
            <Text fz={14} c={token("muted")}>
              {t("realEstate.sales.noLink")}{" "}
              <Anchor component="button" type="button" fz={14} c={token("link")} onClick={onEdit}>
                {t("realEstate.actions.edit")}
              </Anchor>
            </Text>
          )
        )}
        {property.area_sqm === null ? (
          <Note tone="soft">
            <Stack gap={8} align="flex-start">
              {t("realEstate.form.errors.no_area")}
              <ActionButton onClick={onEdit}>{t("realEstate.actions.edit")}</ActionButton>
            </Stack>
          </Note>
        ) : (
          <form
            noValidate
            onSubmit={(e) => {
              e.preventDefault();
              check();
            }}
          >
            <Stack gap={16}>
              {rows.map((row, i) => (
                <Box
                  key={row.key}
                  component="fieldset"
                  m={0}
                  p="8px 14px 14px"
                  style={{ border: `1px solid ${token("line")}`, borderRadius: 12, minWidth: 0 }}
                >
                  <legend style={{ fontSize: 14, fontWeight: 600 }}>
                    {t("realEstate.sales.sale", { n: i + 1 })}
                  </legend>
                  <Group gap={12} align="flex-start">
                    {FIELDS.map((field) => (
                      <TextInput
                        key={field}
                        type={field === "date" ? "date" : "text"}
                        label={t(`realEstate.sales.fields.${field}`, { currency: symbol })}
                        value={row[field]}
                        {...(field === "date"
                          ? { max: todayIso() }
                          : { dir: "ltr", inputMode: field === "floor" ? "text" : "decimal" })}
                        {...(field === "share" ? { placeholder: "1" } : {})}
                        required={field === "date" || field === "sqm" || field === "price"}
                        onChange={(e) => {
                          const text = e.currentTarget.value;
                          change(rows.map((r) => (r === row ? { ...r, [field]: text } : r)));
                        }}
                        error={
                          tried && !isBlank(row) && isWrong(row, field)
                            ? t(`realEstate.sales.wrong.${field}`)
                            : undefined
                        }
                        style={{ flex: "1 1 130px" }}
                      />
                    ))}
                  </Group>
                  {row.note && (
                    <Text fz={13} c={token("muted")} mt={8}>
                      <bdi>{row.note}</bdi>
                    </Text>
                  )}
                  {rows.length > 1 && (
                    <Box mt={8}>
                      <ActionButton
                        aria-label={t("realEstate.sales.removeOf", { n: i + 1 })}
                        onClick={() => {
                          change(rows.filter((r) => r !== row));
                        }}
                      >
                        {t("realEstate.sales.remove")}
                      </ActionButton>
                    </Box>
                  )}
                </Box>
              ))}
              <Text fz={13} c={token("muted")}>
                {t("realEstate.sales.shareHint")}
              </Text>
              {tried && filled.length === 0 && (
                <Note tone="loss" role="alert">
                  {t("realEstate.sales.none")}
                </Note>
              )}
              <Group gap={8}>
                <ActionButton
                  onClick={() => {
                    change([...rows, rowOf(nextKey)]);
                    setNextKey(nextKey + 1);
                  }}
                >
                  {t("realEstate.sales.add")}
                </ActionButton>
                <ActionButton primary={!found} type="submit" loading={preview.isPending}>
                  {t("realEstate.sales.check")}
                </ActionButton>
              </Group>
            </Stack>
          </form>
        )}
        <ChangeError error={preview.error} />
        {found && (
          <Result
            found={found}
            currency={property.currency}
            numbers={numbers}
            agreed={agreed}
            onAgree={(key, yes) => {
              const next = new Set(agreed);
              if (yes) next.add(key);
              else next.delete(key);
              setAgreed(next);
            }}
          />
        )}
        <ChangeError error={save.error} />
        {amount !== null && (
          <Group gap={8}>
            <ActionButton
              primary
              disabled={unanswered}
              loading={save.isPending}
              onClick={() => {
                save.mutate({ ...body, amount, agreed: [...agreed] }, { onSuccess: onClose });
              }}
            >
              {t("realEstate.sales.save")}
            </ActionButton>
          </Group>
        )}
      </Stack>
    </Modal>
  );
}
