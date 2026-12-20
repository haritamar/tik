import { Group, Modal, NativeSelect, Stack, Text, TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso } from "../../analytics/dates";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { ActionButton } from "../dataPage/ui";
import { ChangeError, ConfirmDelete } from "./PropertyForm";
import {
  amountOf,
  type Property,
  type PropertyValue,
  startOf,
  useDeleteValue,
  useSaveValue,
} from "./realEstateApi";

const KINDS = ["appraisal", "comparable_sales", "known_value", "tax_assessment"] as const;
type Kind = PropertyValue["kind"];

/** Enters what a property was worth on a day, and corrects or deletes a value entered before. */
export function ValuesDialog({
  property,
  onSales,
  onClose,
}: {
  property: Property;
  /** Opens the form of similar homes sold: for a new estimate, or to correct one made there. */
  onSales: (value: PropertyValue | null) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const save = useSaveValue(property.account_id);
  const remove = useDeleteValue(property.account_id);
  const today = todayIso();
  const start = startOf(property);
  const [editing, setEditing] = useState<number | null>(null);
  const [date, setDate] = useState(today);
  const [monthOnly, setMonthOnly] = useState(false);
  const [amount, setAmount] = useState("");
  const [kind, setKind] = useState<Kind>("appraisal");
  const [tried, setTried] = useState(false);
  const badDate = date === "" || date > today;
  const badAmount = amountOf(amount) === null;

  function fill(v: PropertyValue | null) {
    setEditing(v?.id ?? null);
    setDate(v?.date ?? today);
    setMonthOnly(v?.month_only ?? false);
    setAmount(v?.amount ?? "");
    setKind(v?.kind ?? "appraisal");
    setTried(false);
    save.reset();
  }
  const dayOf = (v: PropertyValue) => (v.month_only ? formatMonth(v.date) : formatDate(v.date));

  return (
    <Modal
      opened
      onClose={onClose}
      title={t("realEstate.values.title", { name: property.name })}
      closeButtonProps={{ "aria-label": t("realEstate.values.close") }}
      size="lg"
      centered
    >
      <Stack gap={16}>
        <Text fz={14} c={token("muted")}>
          {t("realEstate.values.note")}
        </Text>
        <Group gap={8}>
          <ActionButton
            onClick={() => {
              onSales(null);
            }}
          >
            {t("realEstate.sales.open")}
          </ActionButton>
        </Group>
        <form
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            setTried(true);
            const given = amountOf(amount);
            if (badDate || given === null) return;
            save.mutate(
              { valueId: editing, body: { date, month_only: monthOnly, amount: given, kind } },
              {
                onSuccess: () => {
                  fill(null);
                },
              },
            );
          }}
        >
          <Stack gap={12}>
            <Group gap={12} align="flex-start">
              <TextInput
                type="date"
                label={t("realEstate.values.date")}
                value={date}
                max={today}
                required
                onChange={(e) => {
                  setDate(e.currentTarget.value);
                  setMonthOnly(false);
                }}
                error={tried && badDate ? t("realEstate.form.required.date") : undefined}
                style={{ flex: "1 1 160px" }}
              />
              <TextInput
                label={t("realEstate.values.amount", {
                  currency: property.currency === "ILS" ? "₪" : "$",
                })}
                value={amount}
                inputMode="decimal"
                dir="ltr"
                required
                data-autofocus
                onChange={(e) => {
                  setAmount(e.currentTarget.value);
                }}
                error={tried && badAmount ? t("realEstate.form.required.amount") : undefined}
                style={{ flex: "1 1 160px" }}
              />
              <NativeSelect
                label={t("realEstate.values.kind")}
                value={kind}
                data={KINDS.map((k) => ({
                  value: k,
                  label: t(`realEstate.values.kinds.${k}`),
                }))}
                onChange={(e) => {
                  setKind(e.currentTarget.value as Kind);
                }}
                style={{ flex: "1 1 180px" }}
              />
            </Group>
            <ChangeError error={save.error} />
            <Group gap={8}>
              <ActionButton primary type="submit" loading={save.isPending}>
                {t(editing === null ? "realEstate.values.add" : "realEstate.values.save")}
              </ActionButton>
              {editing !== null && (
                <ActionButton
                  onClick={() => {
                    fill(null);
                  }}
                >
                  {t("realEstate.values.cancel")}
                </ActionButton>
              )}
            </Group>
          </Stack>
        </form>
        <Text component="h3" fz={16} fw={600} m={0}>
          {t("realEstate.values.list")}
        </Text>
        <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {[...property.values].reverse().map((v) => (
            <li
              key={v.id}
              style={{ borderTop: `1px solid ${token("line")}`, padding: "10px 0", fontSize: 14 }}
            >
              <Group justify="space-between" gap={8}>
                <Stack gap={0}>
                  <b>
                    <Isolated>{formatMoney(v.amount, property.currency, language)}</Isolated>
                  </b>
                  <span style={{ color: token("muted") }}>
                    {t(`realEstate.values.kinds.${v.kind}`)}, <Isolated>{dayOf(v)}</Isolated>
                    {v.id === start?.id && ` · ${t("realEstate.values.start")}`}
                  </span>
                  {v.sales && v.low !== null && v.high !== null && (
                    <span style={{ color: token("muted") }}>
                      {t("realEstate.sales.madeOf", { count: v.sales.length })}{" "}
                      {t("property.range", {
                        low: formatMoney(v.low, property.currency, language),
                        high: formatMoney(v.high, property.currency, language),
                      })}
                    </span>
                  )}
                </Stack>
                {v.id !== start?.id && (
                  <Group gap={8}>
                    <ActionButton
                      aria-label={t("realEstate.values.editOf", { date: dayOf(v) })}
                      onClick={() => {
                        if (v.sales) onSales(v);
                        else fill(v);
                      }}
                    >
                      {t("realEstate.values.edit")}
                    </ActionButton>
                    <ConfirmDelete
                      label={t("realEstate.values.delete")}
                      ariaLabel={t("realEstate.values.deleteOf", { date: dayOf(v) })}
                      question={t("realEstate.values.deleteAsk", { date: dayOf(v) })}
                      busy={remove.isPending}
                      onDelete={() => {
                        remove.mutate(v.id, {
                          onSuccess: () => {
                            if (editing === v.id) fill(null);
                          },
                        });
                      }}
                    />
                  </Group>
                )}
              </Group>
            </li>
          ))}
        </ul>
        <ChangeError error={remove.error} />
      </Stack>
    </Modal>
  );
}
