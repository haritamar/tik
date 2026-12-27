import { Anchor, Box, Checkbox, Group, Modal, Stack, Text, TextInput } from "@mantine/core";
import { useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso } from "../../analytics/dates";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { ActionButton, type jumpTarget, Note } from "../dataPage/ui";
import { nearestFirst, sameBuilding } from "./landParcel";
import { NadlanLink } from "./NadlanLink";
import { ChangeError } from "./PropertyForm";
import {
  amountOf,
  type Comparison,
  type Property,
  type PropertyValue,
  type Sale,
  type SalesFile,
  type SalesIn,
  usePreviewSales,
  useReadSalesFile,
  useSaveSales,
} from "./realEstateApi";
import { type FileQuestion, questionsOf, SalesFileButton, SalesFileNotes } from "./SalesFileNotes";

const FIELDS = ["date", "sqm", "price", "rooms", "floor", "share"] as const;
type Field = (typeof FIELDS)[number];
/** A sale as typed. The rest is only carried along, of a sale read from a file: its note, the parts
 * it was joined from, the Tax Authority's value and where it is in the land registry. */
type Row = Record<Field, string> & {
  key: number;
  note: string | null;
  parts: Sale["parts"];
  sale_value: string | null;
  land_parcel: string | null;
  /** The file it was read from, by its id here. */
  from: number | null;
};

interface Form {
  rows: Row[];
  /** The files read into it, each with what was answered about it. */
  files: { id: number; file: SalesFile; agreed: ReadonlySet<FileQuestion> }[];
  nextKey: number;
  tooMany: boolean;
}
const MOST_SALES = 200; // in one estimate, as the API takes them

const PATTERNS = {
  rooms: /^\d{1,3}(\.\d{1,2})?$/,
  floor: /^(-\d|-1\d|[12]?\d{1,2})$/,
  share: /^(0?\.\d{1,6}|1(\.0{1,6})?)$/,
};

function rowOf(key: number, sale?: Sale, from: number | null = null): Row {
  return {
    key,
    date: sale?.date ?? "",
    sqm: sale?.area_sqm ?? "",
    price: sale?.price ?? "",
    rooms: sale?.rooms ?? "",
    floor: sale?.floor?.toString() ?? "",
    share: sale && sale.share !== "1" ? sale.share : "",
    note: sale?.note ?? null,
    parts: sale?.parts ?? [],
    sale_value: sale?.sale_value ?? null,
    land_parcel: sale?.land_parcel ?? null,
    from,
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
    parts: row.parts,
    sale_value: row.sale_value,
    land_parcel: row.land_parcel,
  };
}

/** What the sales come to: the estimate, what is said of them, and what is asked. `numbers`: each
 * sale's number in the form. Data shows it too, of sales an assistant prepared: there
 * (`prepared`) a sale can only be left out or sent again, so what it says differs, and someone who
 * can't answer has no `onAgree`. */
export function SalesResult({
  found,
  property: { currency, area_sqm: own },
  sales,
  numbers,
  agreed,
  prepared = false,
  disabled = false,
  asks = {},
  onAgree,
}: {
  found: Comparison;
  property: Pick<Property, "currency" | "area_sqm">;
  sales: { area_sqm: string; sale_value?: string | null }[];
  numbers: number[];
  agreed: ReadonlySet<string>;
  prepared?: boolean;
  disabled?: boolean;
  /** What makes the group of questions one a link can move to. */
  asks?: Partial<ReturnType<typeof jumpTarget>>;
  onAgree: ((key: string, yes: boolean) => void) | null;
}) {
  const { t } = useTranslation();
  const ask = t(
    !prepared
      ? "realEstate.sales.ask"
      : onAgree === null
        ? "data.addedSales.askViewer"
        : "data.addedSales.ask",
  );
  const wordsOf = (code: Comparison["checks"][number]["code"]) =>
    prepared && (code === "part" || code === "same_home" || code === "own_home")
      ? (`data.addedSales.checks.${code}` as const)
      : (`realEstate.sales.checks.${code}` as const);
  const { language } = useLanguage();
  const money = (v: string | undefined) => formatMoney(v ?? "0", currency, language);
  const worded = (c: Comparison["checks"][number]) =>
    t(wordsOf(c.code), {
      n: numbers[c.sale],
      other: c.other === null ? "" : numbers[c.other],
      perSqm: money(found.sales[c.sale]?.per_sqm),
      whole: money(found.sales[c.sale]?.whole),
      low: money(c.low ?? undefined),
      high: money(c.high ?? undefined),
      value: money(sales[c.sale]?.sale_value ?? undefined),
      sqm: sales[c.sale]?.area_sqm,
      own: own,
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
                ? prepared
                  ? "data.addedSales.awaiting"
                  : "realEstate.sales.awaiting"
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
        <Stack gap={8} role="group" aria-label={ask} {...asks}>
          <Text fz={14} fw={600}>
            {ask}
          </Text>
          {asked.map((c) => (
            <Checkbox
              key={c.key}
              label={worded(c)}
              checked={agreed.has(c.key)}
              disabled={disabled || onAgree === null}
              onChange={(e) => {
                onAgree?.(c.key, e.currentTarget.checked);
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
 * to correct. `file`: sales already read from a file, to start with.
 */
export function SalesDialog({
  property,
  value,
  file,
  sentFile = null,
  onEdit,
  onSaved,
  onClose,
}: {
  property: Property;
  value: PropertyValue | null;
  file?: SalesFile;
  /** Which waiting file `file` is, if an assistant sent it: saving settles it. */
  sentFile?: number | null;
  onEdit: () => void;
  onSaved?: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const preview = usePreviewSales(property.account_id);
  const save = useSaveSales(property.account_id);
  const read = useReadSalesFile(property.account_id);
  const [form, setForm] = useState<Form>(() => {
    const sales = value?.sales ??
      (file && nearestFirst(file.sales, property.land_parcel)) ?? [undefined, undefined, undefined];
    return {
      rows: sales.map((s, i) => rowOf(i, s, file ? 0 : null)),
      files: file ? [{ id: 0, file, agreed: new Set() }] : [],
      nextKey: sales.length,
      tooMany: false,
    };
  });
  // A file that arrives is added to the form as it is then, not as it was when the file was chosen.
  const latest = useRef(form);
  useLayoutEffect(() => {
    latest.current = form;
  }, [form]);
  const { rows, nextKey, tooMany } = form;
  // A file with none of its sales left has nothing more to say or to ask.
  const files = form.files.filter((f) => rows.some((r) => r.from === f.id));
  const [agreed, setAgreed] = useState<ReadonlySet<string>>(new Set());
  const [tried, setTried] = useState(false);
  const symbol = property.currency === "ILS" ? "₪" : "$";
  const filled = rows.filter((r) => !isBlank(r));
  const numbers = filled.map((r) => rows.indexOf(r) + 1);
  const body: SalesIn = { sales: filled.map(saleOf), value_id: value?.id ?? null };
  const found = preview.data;
  const amount = found?.amount ?? null;
  const unanswered =
    (found?.checks.some((c) => c.asks && !agreed.has(c.key)) ?? false) ||
    files.some((f) => questionsOf(f.file, property.account_id).some((q) => !f.agreed.has(q)));

  /** A change to the sales: what was made of them no longer holds. */
  function forget() {
    setAgreed(new Set());
    preview.reset();
    save.reset();
  }

  function change(next: Row[]) {
    setForm((now) => ({ ...now, rows: next, tooMany: false }));
    forget();
  }

  /** A file's sales, after those already entered, those in the property's building first. One
   * with too many changes nothing, so the estimate and its answers stay. */
  function add(added: SalesFile) {
    const now = latest.current;
    const entered = now.rows.filter((r) => !isBlank(r));
    if (entered.length + added.sales.length > MOST_SALES) {
      setForm({ ...now, tooMany: true });
      return;
    }
    const id = now.nextKey;
    setForm({
      rows: [
        ...entered,
        ...nearestFirst(added.sales, property.land_parcel).map((s, i) => rowOf(id + i, s, id)),
      ],
      files: [...now.files, { id, file: added, agreed: new Set() }],
      nextKey: id + added.sales.length,
      tooMany: false,
    });
    forget();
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
        {property.country === "IL" && property.area_sqm !== null && (
          <SalesFileButton
            reading={read.isPending}
            error={read.error}
            disabled={save.isPending}
            onChoose={(chosen) => {
              read.mutate(chosen, { onSuccess: add });
            }}
          />
        )}
        {tooMany && (
          <Note tone="loss" role="alert">
            {t("realEstate.sales.file.tooMany", { most: MOST_SALES })}
          </Note>
        )}
        {files.map((f) => (
          <SalesFileNotes
            key={f.id}
            file={f.file}
            propertyId={property.account_id}
            landParcel={property.land_parcel}
            agreed={f.agreed}
            onRemove={() => {
              change(rows.filter((row) => row.from !== f.id));
            }}
            onAgree={(question, yes) => {
              const next = new Set(f.agreed);
              if (yes) next.add(question);
              else next.delete(question);
              setForm((now) => ({
                ...now,
                files: now.files.map((o) => (o.id === f.id ? { ...o, agreed: next } : o)),
              }));
            }}
          />
        ))}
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
                    {sameBuilding(row.land_parcel, property.land_parcel) &&
                      ` · ${t("realEstate.sales.sameBuilding")}`}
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
                          // What the file said of its price no longer holds once that changes.
                          const own =
                            field === "price" || field === "share"
                              ? { parts: [], sale_value: null }
                              : {};
                          change(
                            rows.map((r) => (r === row ? { ...r, ...own, [field]: text } : r)),
                          );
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
                    setForm((now) => ({ ...now, nextKey: now.nextKey + 1 }));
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
          <SalesResult
            found={found}
            property={property}
            sales={body.sales}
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
              // A file that arrives starts the estimate over, so not while one is being read.
              disabled={unanswered || read.isPending}
              loading={save.isPending}
              onClick={() => {
                save.mutate(
                  {
                    ...body,
                    amount,
                    agreed: [...agreed],
                    ...(sentFile !== null && { sent_file: sentFile }),
                  },
                  {
                    onSuccess: () => {
                      onSaved?.();
                      onClose();
                    },
                  },
                );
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
