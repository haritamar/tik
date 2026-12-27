import {
  Autocomplete,
  Box,
  Checkbox,
  Group,
  Modal,
  NativeSelect,
  Radio,
  Select,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso } from "../../analytics/dates";
import { daysBetween } from "../../analytics/range";
import { useLanguage } from "../../i18n/LanguageProvider";
import { subtractDecimals, sumDecimals } from "../../lib/decimal";
import { formatDate, formatMoney } from "../../lib/format";
import { token } from "../../theme/theme";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import {
  amountOf,
  type Property,
  type PropertyFigures,
  type PropertyValueIn,
  startOf,
  useDeleteProperty,
  useLatestProperty,
  usePlaces,
  useSaveProperty,
} from "./realEstateApi";

type Country = "IL" | "US";
type CostKind = NonNullable<Property["costs"][number]["kind"]>;
const COST_KINDS: CostKind[] = ["purchase_tax", "lawyer", "agent", "index_linkage", "other"];
/** One line of the costs of buying, as typed. */
interface CostLine {
  key: number;
  amount: string;
  date: string;
  kind: CostKind | "";
}
let nextCostKey = 0;
const blankCost = (): CostLine => ({ key: nextCostKey++, amount: "", date: "", kind: "" });
const isBlankCost = (c: CostLine) => c.amount.trim() === "" && c.date === "" && c.kind === "";
/** Where it is in Israel's land registry, as typed. */
interface Land {
  block: string;
  parcel: string;
  sub: string;
}
const LAND = ["block", "parcel", "sub"] as const;
const LAND_PATTERNS = {
  block: /^0*[1-9]\d{0,5}$/,
  parcel: /^0*[1-9]\d{0,4}$/,
  sub: /^0*[1-9]\d{0,4}$/,
};
/** The sub-parcel alone may be left out. */
const isOptional = (field: keyof Land, land: Land) => field === "sub" && land.sub.trim() === "";
type PaidBy = Property["payments"][number]["paid_by"];
const PAID_BY: PaidBy[] = ["owner", "mortgage"];
/** One payment of the price, as typed. */
interface PaymentLine {
  key: number;
  amount: string;
  date: string;
  paidBy: PaidBy;
}
let nextPaymentKey = 0;
const blankPayment = (): PaymentLine => ({
  key: nextPaymentKey++,
  amount: "",
  date: "",
  paidBy: "owner",
});
const isBlankPayment = (p: PaymentLine) => p.amount.trim() === "" && p.date === "";
/** The payments typed so far as the form's lines, or one blank line. */
const paymentLines = (stored: Property["payments"]): PaymentLine[] =>
  stored.length > 0
    ? stored.map((p) => ({
        key: nextPaymentKey++,
        amount: p.amount,
        date: p.date,
        paidBy: p.paid_by,
      }))
    : [blankPayment()];
type Mortgage = "unknown" | "yes" | "no";
const CURRENCY: Record<Country, string> = { IL: "ILS", US: "USD" };

/** What went wrong with a change to a property, in words. */
export function ChangeError({ error, fallback }: { error: unknown; fallback?: string }) {
  const { t } = useTranslation();
  if (!error) return null;
  return (
    <Note tone="loss" role="alert">
      {t(`realEstate.form.errors.${errorCode(error)}`, {
        defaultValue: fallback ?? t("realEstate.form.failed"),
      })}
    </Note>
  );
}

/** A delete that asks once more, in place. */
export function ConfirmDelete({
  label,
  ariaLabel,
  question,
  busy,
  onDelete,
}: {
  label: string;
  ariaLabel?: string;
  question: string;
  busy: boolean;
  onDelete: () => void;
}) {
  const { t } = useTranslation();
  const [asking, setAsking] = useState(false);
  if (!asking)
    return (
      <ActionButton
        {...(ariaLabel ? { "aria-label": ariaLabel } : {})}
        c={token("loss")}
        onClick={() => {
          setAsking(true);
        }}
      >
        {label}
      </ActionButton>
    );
  return (
    <Group gap={8} role="group" aria-label={question}>
      <Text fz={14}>{question}</Text>
      <ActionButton c={token("loss")} loading={busy} onClick={onDelete}>
        {t("realEstate.form.deleteYes")}
      </ActionButton>
      <ActionButton
        onClick={() => {
          setAsking(false);
        }}
      >
        {t("realEstate.form.deleteNo")}
      </ActionButton>
    </Group>
  );
}

/**
 * Adds a property or corrects one. Asked for: a name, the country, how it is used, and one
 * starting point (the purchase, or a value known on a day). The rest is optional, each field
 * saying what it improves.
 */
export function PropertyForm({
  property,
  figures,
  onClose,
}: {
  property?: Property;
  figures?: PropertyFigures | undefined;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const places = usePlaces();
  const save = useSaveProperty();
  const latest = useLatestProperty();
  const remove = useDeleteProperty();
  const start = property && startOf(property);
  const today = todayIso();

  const [name, setName] = useState(property?.name ?? "");
  const [country, setCountry] = useState<Country>(property?.country === "US" ? "US" : "IL");
  const [use, setUse] = useState<Property["occupancy"] | null>(property?.occupancy ?? null);
  const [from, setFrom] = useState<"bought" | "known" | null>(
    start ? (start.kind === "purchase" ? "bought" : "known") : null,
  );
  const [date, setDate] = useState(start?.date ?? "");
  const [monthOnly, setMonthOnly] = useState(start?.month_only ?? false);
  const [price, setPrice] = useState(start?.amount ?? "");
  const [city, setCity] = useState(property?.city ?? "");
  const [national, setNational] = useState(false);
  const [area, setArea] = useState(property?.index_series ?? null);
  const [street, setStreet] = useState(property?.street ?? "");
  const [nadlan, setNadlan] = useState(property?.nadlan_url ?? "");
  const [land, setLand] = useState<Land>(() => {
    const [block = "", parcel = "", sub = ""] = property?.land_parcel?.split("-") ?? [];
    return { block, parcel, sub };
  });
  const [sqm, setSqm] = useState(property?.area_sqm ?? "");
  const [costs, setCosts] = useState<CostLine[]>(() =>
    property && property.costs.length > 0
      ? property.costs.map((c) => ({
          key: nextCostKey++,
          amount: c.amount,
          date: c.date ?? "",
          kind: c.kind ?? "",
        }))
      : [blankCost()],
  );
  const changeCost = (key: number, change: Partial<CostLine>) => {
    setCosts((all) => all.map((c) => (c.key === key ? { ...c, ...change } : c)));
  };
  const [several, setSeveral] = useState((property?.payments.length ?? 0) > 0);
  const [payments, setPayments] = useState(() => paymentLines(property?.payments ?? []));
  const changePayment = (key: number, change: Partial<PaymentLine>) => {
    setPayments((all) => all.map((p) => (p.key === key ? { ...p, ...change } : p)));
  };
  const [current, setCurrent] = useState("");
  const [currentDate, setCurrentDate] = useState(today);
  const [mortgage, setMortgage] = useState<Mortgage>(
    property?.has_mortgage == null ? "unknown" : property.has_mortgage ? "yes" : "no",
  );
  const [tried, setTried] = useState(false);

  const currency = CURRENCY[country];
  const symbol = currency === "ILS" ? "₪" : "$";
  const costsInFile = figures?.costs_in_rows === true;
  const asksCosts = from === "bought" && !costsInFile;
  const isDay = (day: string) => day !== "" && day <= today;
  // A file's payments count instead of those typed: the form then only says so, until the typed
  // ones are what refuses the price. They count again without the file, so they must fit it too.
  const paymentsInFile = property?.payments_in_rows === true;
  const [showTyped, setShowTyped] = useState(false);
  const asksPayments = from === "bought" && (!paymentsInFile || showTyped);
  const listed = asksPayments && several ? payments.filter((p) => !isBlankPayment(p)) : [];
  const paid = sumDecimals(listed.map((p) => amountOf(p.amount) ?? "0"));
  const typedPayments = listed.map((p) => ({
    date: p.date,
    amount: amountOf(p.amount) ?? "",
    paid_by: p.paidBy,
  }));
  const storedPayments = (property?.payments ?? []).map((p) => ({
    date: p.date,
    amount: p.amount,
    paid_by: p.paid_by,
  }));
  const changedPayments = JSON.stringify(typedPayments) !== JSON.stringify(storedPayments);
  const priceOk = amountOf(price);
  // What of the price the payments leave to pay the seller (exact decimals, not floats).
  const toPay = priceOk !== null && listed.length > 0 ? subtractDecimals(priceOk, paid) : null;
  const aboveTheDay = toPay?.startsWith("-") === true;
  const landTyped = country === "IL" && LAND.some((f) => land[f].trim() !== "");
  const wrongLand = (field: keyof Land) =>
    landTyped && !(LAND_PATTERNS[field].test(land[field].trim()) || isOptional(field, land));
  const needed = {
    land: LAND.some(wrongLand),
    name: name.trim() === "",
    use: use === null,
    start: from === null,
    date: from !== null && !isDay(date),
    price: from !== null && amountOf(price) === null,
    sqm: sqm.trim() !== "" && amountOf(sqm) === null,
    costs: asksCosts && costs.some((c) => !isBlankCost(c) && amountOf(c.amount) === null),
    costDates: asksCosts && costs.some((c) => c.date !== "" && !isDay(c.date)),
    payments: listed.some((p) => amountOf(p.amount) === null),
    paymentDates: listed.some((p) => !isDay(p.date)),
    paymentsAbove: aboveTheDay,
    current: current.trim() !== "" && amountOf(current) === null,
    currentDate: current.trim() !== "" && !isDay(currentDate),
  };
  // What was paid before the purchase counts on its day. So long before it, the year may be wrong:
  // the form asks once, and saves when asked to again with the same days.
  const savedDays = new Set([...(property?.costs ?? []), ...storedPayments].map((x) => x.date));
  const longBefore = [
    ...(asksCosts ? costs.map((c) => c.date) : []),
    ...listed.map((p) => p.date),
  ].filter(
    (day) =>
      isDay(day) &&
      isDay(date) &&
      daysBetween(day, date) > 365 &&
      !(date === start?.date && savedDays.has(day)),
  );
  // A file's rows count on the purchase day too. The form doesn't show them, so it is the purchase
  // day that may be wrong: asked only when that is new.
  const fileLongBefore =
    from === "bought" && isDay(date) && !(start?.kind === "purchase" && date === start.date)
      ? (property?.paid_days_in_rows ?? []).filter((day) => daysBetween(day, date) > 365)
      : [];
  const firstInFile = fileLongBefore[0];
  const anyLongBefore = longBefore.length > 0 || firstInFile !== undefined;
  const longBeforeKey = [date, ...longBefore, "file", ...fileLongBefore].join();
  const [askedLongBefore, setAskedLongBefore] = useState("");
  const asksLongBefore = anyLongBefore && askedLongBefore === longBeforeKey;
  const wrong = (field: keyof typeof needed, text: string): ReactNode =>
    tried && needed[field] ? text : undefined;
  const amountText = t("realEstate.form.required.amount");
  const dateText = t("realEstate.form.required.date");

  function submit() {
    setTried(true);
    if (Object.values(needed).some(Boolean) || use === null || from === null) return;
    if (anyLongBefore && !asksLongBefore) {
      setAskedLongBefore(longBeforeKey);
      return;
    }
    const kind =
      from === "bought"
        ? ("purchase" as const)
        : start && start.kind !== "purchase"
          ? start.kind
          : ("known_value" as const);
    const first: PropertyValueIn = {
      date,
      month_only: monthOnly,
      amount: amountOf(price) ?? "",
      kind,
    };
    const series =
      country === "US"
        ? { index_series: area }
        : national && places.data
          ? { index_series: places.data.national }
          : {};
    const typed = costs
      .filter((c) => !isBlankCost(c))
      .map((c) => ({
        amount: amountOf(c.amount) ?? "",
        date: c.date === "" ? null : c.date,
        kind: c.kind === "" ? null : c.kind,
      }));
    const stored = property?.costs.map((c) => ({ amount: c.amount, date: c.date, kind: c.kind }));
    // The payments only when they changed: saving them again would make their rows anew. A property
    // that is no longer a purchase has none.
    const details = {
      ...(changedPayments &&
      (asksPayments || (from !== "bought" && (property?.payments.length ?? 0) > 0))
        ? { payments: typedPayments }
        : {}),
      name: name.trim(),
      occupancy: use,
      city: city.trim() || null,
      street: street.trim() || null,
      area_sqm: amountOf(sqm),
      ...(country === "IL"
        ? {
            nadlan_link: nadlan.trim() || null,
            land_parcel: landTyped
              ? LAND.map((f) => land[f].trim())
                  .filter(Boolean)
                  .join("-")
              : null,
          }
        : {}),
      has_mortgage: mortgage === "unknown" ? null : mortgage === "yes",
      // Only when they changed: saving them again would make their rows anew.
      ...(asksCosts && JSON.stringify(typed) !== JSON.stringify(stored) ? { costs: typed } : {}),
      ...series,
    };
    const onSuccess = onClose;
    if (!property) {
      const now = amountOf(current);
      save.mutate(
        {
          id: null,
          body: {
            ...details,
            country,
            first_value: first,
            ...(now === null
              ? {}
              : {
                  current_value: {
                    date: currentDate,
                    month_only: false,
                    amount: now,
                    kind: "known_value",
                  },
                }),
          },
        },
        { onSuccess },
      );
      return;
    }
    const moved =
      start?.date !== first.date ||
      start.month_only !== first.month_only ||
      start.amount !== first.amount ||
      start.kind !== first.kind;
    save.mutate(
      { id: property.account_id, body: { ...details, ...(moved ? { first_value: first } : {}) } },
      {
        onSuccess,
        onError: (error) => {
          if (showTyped || errorCode(error) !== "typed_payments_above_price") return;
          // As they are now (a refused save reads the property again), not as when the form
          // opened: saving an older list would replace payments that were never shown.
          const typedNow = latest(property.account_id)?.payments ?? [];
          if (typedNow.length === 0) return;
          setShowTyped(true);
          setSeveral(true);
          setPayments(paymentLines(typedNow));
        },
      },
    );
  }

  const towns = places.data?.towns.map((town) => town[language]) ?? [];
  const areas = places.data?.areas.map((a) => ({ value: a.series, label: a.name })) ?? [];
  const unknownCity = save.error && errorCode(save.error) === "unknown_city";
  return (
    <Modal
      opened
      onClose={onClose}
      title={t(property ? "realEstate.form.editTitle" : "realEstate.form.addTitle")}
      closeButtonProps={{ "aria-label": t("realEstate.values.close") }}
      size="lg"
      centered
    >
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        <Stack gap={16}>
          <TextInput
            label={t("realEstate.form.name")}
            description={t("realEstate.form.nameHint")}
            value={name}
            maxLength={200}
            required
            data-autofocus
            onChange={(e) => {
              setName(e.currentTarget.value);
            }}
            error={wrong("name", t("realEstate.form.required.name"))}
          />
          <NativeSelect
            label={t("realEstate.form.country")}
            {...(property ? { description: t("realEstate.form.countryFixed") } : {})}
            value={country}
            disabled={property !== undefined}
            data={(["IL", "US"] as const).map((c) => ({
              value: c,
              label: t(`realEstate.form.countries.${c}`),
            }))}
            onChange={(e) => {
              setCountry(e.currentTarget.value === "US" ? "US" : "IL");
              setCity("");
              setNational(false);
              setArea(null);
            }}
          />
          <Radio.Group
            label={t("realEstate.form.use")}
            description={t("realEstate.form.useHint")}
            required
            value={use}
            onChange={(v) => {
              setUse(v === "lived_in" ? "lived_in" : "rented");
            }}
            error={wrong("use", t("realEstate.form.required.use"))}
          >
            <Group gap={20} mt={8}>
              {(["rented", "lived_in"] as const).map((v) => (
                <Radio key={v} value={v} label={t(`realEstate.use.${v}`)} />
              ))}
            </Group>
          </Radio.Group>
          <Radio.Group
            label={t("realEstate.form.start")}
            required
            value={from}
            onChange={(v) => {
              setFrom(v === "bought" ? "bought" : "known");
              if (!start) return;
              // The purchase and a known value are different facts: one's day and amount
              // aren't offered as the other's.
              const same = (v === "bought") === (start.kind === "purchase");
              setDate(same ? start.date : "");
              setMonthOnly(same && start.month_only);
              setPrice(same ? start.amount : "");
            }}
            error={wrong("start", t("realEstate.form.required.start"))}
          >
            <Stack gap={8} mt={8}>
              {(["bought", "known"] as const).map((v) => (
                <Radio key={v} value={v} label={t(`realEstate.form.${v}`)} />
              ))}
            </Stack>
          </Radio.Group>
          {from !== null && (
            <>
              <Group gap={12} align="flex-start">
                <TextInput
                  type="date"
                  label={t(
                    from === "bought" ? "realEstate.form.boughtDate" : "realEstate.form.knownDate",
                  )}
                  value={date}
                  max={today}
                  required
                  onChange={(e) => {
                    setDate(e.currentTarget.value);
                  }}
                  error={wrong("date", dateText)}
                  style={{ flex: "1 1 180px" }}
                />
                <TextInput
                  label={t(from === "bought" ? "realEstate.form.price" : "realEstate.form.worth", {
                    currency: symbol,
                  })}
                  value={price}
                  inputMode="decimal"
                  dir="ltr"
                  required
                  onChange={(e) => {
                    setPrice(e.currentTarget.value);
                  }}
                  error={wrong("price", amountText)}
                  {...(from === "bought"
                    ? { description: t("realEstate.form.priceHint"), inputWrapperOrder: ORDER }
                    : {})}
                  style={{ flex: "1 1 180px" }}
                />
              </Group>
              <Checkbox
                label={t("realEstate.form.monthOnly")}
                checked={monthOnly}
                onChange={(e) => {
                  setMonthOnly(e.currentTarget.checked);
                }}
              />
            </>
          )}
          {from === "bought" && paymentsInFile && (
            <Text fz={14} c={token("muted")}>
              {t("realEstate.form.paymentsInFile")}
              {showTyped && ` ${t("realEstate.form.paymentsTyped")}`}
            </Text>
          )}
          {asksPayments && (
            <Stack gap={8} role="group" aria-label={t("realEstate.form.paymentsLabel")}>
              <Checkbox
                label={t("realEstate.form.several")}
                description={t("realEstate.form.severalHint")}
                checked={several}
                onChange={(e) => {
                  setSeveral(e.currentTarget.checked);
                }}
              />
              {several && (
                <>
                  {payments.map((p, i) => (
                    <Group key={p.key} gap={8} align="flex-start" role="group">
                      <TextInput
                        type="date"
                        aria-label={t("realEstate.form.paymentDate", { n: i + 1 })}
                        value={p.date}
                        max={today}
                        onChange={(e) => {
                          changePayment(p.key, { date: e.currentTarget.value });
                        }}
                        error={tried && !isBlankPayment(p) && !isDay(p.date) ? dateText : undefined}
                        style={{ flex: "1 1 150px" }}
                      />
                      <TextInput
                        aria-label={t("realEstate.form.paymentAmount", { n: i + 1 })}
                        placeholder={t("realEstate.form.costAmountPlaceholder")}
                        value={p.amount}
                        inputMode="decimal"
                        dir="ltr"
                        onChange={(e) => {
                          changePayment(p.key, { amount: e.currentTarget.value });
                        }}
                        error={
                          tried && !isBlankPayment(p) && amountOf(p.amount) === null
                            ? amountText
                            : undefined
                        }
                        style={{ flex: "1 1 120px" }}
                      />
                      <NativeSelect
                        aria-label={t("realEstate.form.paymentPaidBy", { n: i + 1 })}
                        value={p.paidBy}
                        data={PAID_BY.map((v) => ({
                          value: v,
                          label: t(`realEstate.form.paidBy.${v}`),
                        }))}
                        onChange={(e) => {
                          const v = e.currentTarget.value;
                          changePayment(p.key, { paidBy: PAID_BY.find((x) => x === v) ?? "owner" });
                        }}
                        style={{ flex: "1 1 150px" }}
                      />
                      {payments.length > 1 && (
                        <ActionButton
                          aria-label={t("realEstate.form.paymentRemove", { n: i + 1 })}
                          onClick={() => {
                            setPayments((all) => all.filter((x) => x.key !== p.key));
                          }}
                        >
                          {t("realEstate.form.remove")}
                        </ActionButton>
                      )}
                    </Group>
                  ))}
                  <Box>
                    <ActionButton
                      onClick={() => {
                        setPayments((all) => [...all, blankPayment()]);
                      }}
                    >
                      {t("realEstate.form.paymentAdd")}
                    </ActionButton>
                  </Box>
                  {toPay !== null &&
                    (aboveTheDay ? (
                      <Note tone="loss" role="alert">
                        {t("realEstate.form.paymentsAbove", {
                          paid: formatMoney(paid, currency, language),
                          price: formatMoney(priceOk ?? "0", currency, language),
                        })}
                      </Note>
                    ) : (
                      // With a file's payments counting, what is still to pay isn't up to these.
                      !paymentsInFile && (
                        <Text fz={14} role="status">
                          {t("realEstate.form.toPay", {
                            amount: formatMoney(toPay, currency, language),
                          })}
                        </Text>
                      )
                    ))}
                </>
              )}
            </Stack>
          )}
          <Text component="h3" fz={16} fw={600} m={0}>
            {t("realEstate.form.optional")}
          </Text>
          {from === "bought" &&
            (costsInFile ? (
              <Text fz={14} c={token("muted")}>
                {figures.purchase_costs === null
                  ? t("realEstate.form.costsInFileNoRate")
                  : t("realEstate.form.costsInFile", {
                      amount: formatMoney(figures.purchase_costs, currency, language),
                    })}
              </Text>
            ) : (
              <Stack gap={8} role="group" aria-label={t("realEstate.form.costsLabel")}>
                <Box>
                  <Text fz={14} fw={500}>
                    {t("realEstate.form.costs", { currency: symbol })}
                  </Text>
                  <Text fz={12} c={token("muted")}>
                    {t("realEstate.form.costsHint")}
                  </Text>
                </Box>
                {costs.map((c, i) => (
                  <Group key={c.key} gap={8} align="flex-start" role="group">
                    <TextInput
                      aria-label={t("realEstate.form.costAmount", { n: i + 1 })}
                      placeholder={t("realEstate.form.costAmountPlaceholder")}
                      value={c.amount}
                      inputMode="decimal"
                      dir="ltr"
                      onChange={(e) => {
                        changeCost(c.key, { amount: e.currentTarget.value });
                      }}
                      error={
                        tried && !isBlankCost(c) && amountOf(c.amount) === null
                          ? amountText
                          : undefined
                      }
                      style={{ flex: "1 1 120px" }}
                    />
                    <TextInput
                      type="date"
                      aria-label={t("realEstate.form.costDate", { n: i + 1 })}
                      value={c.date}
                      max={today}
                      onChange={(e) => {
                        changeCost(c.key, { date: e.currentTarget.value });
                      }}
                      error={tried && c.date !== "" && !isDay(c.date) ? dateText : undefined}
                      style={{ flex: "1 1 150px" }}
                    />
                    <NativeSelect
                      aria-label={t("realEstate.form.costKind", { n: i + 1 })}
                      value={c.kind}
                      data={[
                        { value: "", label: t("realEstate.form.costKinds.none") },
                        ...COST_KINDS.map((k) => ({
                          value: k,
                          label: t(`realEstate.form.costKinds.${k}`),
                        })),
                      ]}
                      onChange={(e) => {
                        const v = e.currentTarget.value;
                        changeCost(c.key, { kind: COST_KINDS.find((k) => k === v) ?? "" });
                      }}
                      style={{ flex: "1 1 150px" }}
                    />
                    {costs.length > 1 && (
                      <ActionButton
                        aria-label={t("realEstate.form.costRemove", { n: i + 1 })}
                        onClick={() => {
                          setCosts((all) => all.filter((x) => x.key !== c.key));
                        }}
                      >
                        {t("realEstate.form.remove")}
                      </ActionButton>
                    )}
                  </Group>
                ))}
                <Box>
                  <ActionButton
                    onClick={() => {
                      setCosts((all) => [...all, blankCost()]);
                    }}
                  >
                    {t("realEstate.form.costAdd")}
                  </ActionButton>
                </Box>
              </Stack>
            ))}
          {country === "IL" ? (
            <Autocomplete
              label={t("realEstate.form.city")}
              description={t("realEstate.form.cityHint")}
              value={city}
              data={[...new Set(towns)]}
              limit={20}
              maxLength={200}
              onChange={(v) => {
                setCity(v);
                setNational(false);
              }}
            />
          ) : (
            <>
              <TextInput
                label={t("realEstate.form.city")}
                description={t("realEstate.form.cityHintUs")}
                value={city}
                maxLength={200}
                onChange={(e) => {
                  setCity(e.currentTarget.value);
                }}
              />
              <Select
                label={t("realEstate.form.area")}
                description={t("realEstate.form.areaHint")}
                placeholder={t("realEstate.form.areaNone")}
                value={area}
                data={areas}
                searchable
                clearable
                limit={30}
                onChange={setArea}
              />
            </>
          )}
          <TextInput
            label={t("realEstate.form.street")}
            description={t("realEstate.form.streetHint")}
            value={street}
            maxLength={300}
            onChange={(e) => {
              setStreet(e.currentTarget.value);
            }}
          />
          <TextInput
            label={t("realEstate.form.sqm")}
            description={t("realEstate.form.sqmHint")}
            value={sqm}
            inputMode="decimal"
            dir="ltr"
            onChange={(e) => {
              setSqm(e.currentTarget.value);
            }}
            error={wrong("sqm", amountText)}
          />
          {country === "IL" && (
            <TextInput
              type="url"
              label={t("realEstate.form.nadlan")}
              description={t("realEstate.form.nadlanHint")}
              value={nadlan}
              dir="ltr"
              maxLength={2000}
              onChange={(e) => {
                setNadlan(e.currentTarget.value);
              }}
            />
          )}
          {country === "IL" && (
            <Stack gap={8} role="group" aria-label={t("realEstate.form.landLabel")}>
              <Box>
                <Text fz={14} fw={500}>
                  {t("realEstate.form.landLabel")}
                </Text>
                <Text fz={12} c={token("muted")}>
                  {t("realEstate.form.landHint")}
                </Text>
              </Box>
              <Group gap={12} align="flex-start">
                {LAND.map((field) => (
                  <TextInput
                    key={field}
                    label={t(`realEstate.form.land.${field}`)}
                    value={land[field]}
                    inputMode="numeric"
                    dir="ltr"
                    maxLength={12}
                    onChange={(e) => {
                      const text = e.currentTarget.value;
                      setLand((now) => ({ ...now, [field]: text }));
                    }}
                    error={
                      tried && wrongLand(field) ? t("realEstate.form.required.land") : undefined
                    }
                    style={{ flex: "1 1 120px" }}
                  />
                ))}
              </Group>
            </Stack>
          )}
          {!property && (
            <Group gap={12} align="flex-end">
              <TextInput
                label={t("realEstate.form.current", { currency: symbol })}
                description={t("realEstate.form.currentHint")}
                value={current}
                inputMode="decimal"
                dir="ltr"
                onChange={(e) => {
                  setCurrent(e.currentTarget.value);
                }}
                error={wrong("current", amountText)}
                style={{ flex: "2 1 240px" }}
              />
              <TextInput
                type="date"
                label={t("realEstate.form.currentDate")}
                value={currentDate}
                max={today}
                onChange={(e) => {
                  setCurrentDate(e.currentTarget.value);
                }}
                error={wrong("currentDate", dateText)}
                style={{ flex: "1 1 160px" }}
              />
            </Group>
          )}
          <NativeSelect
            label={t("realEstate.form.mortgage")}
            description={t("realEstate.form.mortgageHint")}
            value={mortgage}
            data={(["unknown", "yes", "no"] as const).map((v) => ({
              value: v,
              label: t(`realEstate.form.mortgages.${v}`),
            }))}
            onChange={(e) => {
              setMortgage(e.currentTarget.value as Mortgage);
            }}
          />
          {!national && <ChangeError error={save.error} />}
          {national && save.error && !unknownCity && <ChangeError error={save.error} />}
          {unknownCity && !national && places.data && (
            <Box>
              <ActionButton
                onClick={() => {
                  setNational(true);
                }}
              >
                {t("realEstate.form.nationalIndex")}
              </ActionButton>
            </Box>
          )}
          {national && <Note tone="soft">{t("realEstate.form.nationalChosen")}</Note>}
          {asksLongBefore && firstInFile !== undefined && (
            <Note tone="warn" role="alert">
              {t("realEstate.form.fileLongBefore", { day: formatDate(firstInFile) })}
            </Note>
          )}
          {asksLongBefore && longBefore.length > 0 && (
            <Note tone="warn" role="alert">
              {t("realEstate.form.longBefore", {
                days: [...new Set(longBefore)]
                  .sort()
                  .map((d) => formatDate(d))
                  .join(", "),
              })}
            </Note>
          )}
          <Group gap={8}>
            <ActionButton primary type="submit" loading={save.isPending}>
              {t(asksLongBefore ? "realEstate.form.saveAnyway" : "realEstate.form.save")}
            </ActionButton>
            <ActionButton onClick={onClose}>{t("realEstate.form.cancel")}</ActionButton>
          </Group>
          {property && (
            <Box style={{ borderTop: `1px solid ${token("line")}`, paddingTop: 16 }}>
              <Stack gap={8} align="flex-start">
                <ConfirmDelete
                  label={t("realEstate.form.delete")}
                  question={
                    property.rows === 0
                      ? t("realEstate.form.deleteAsk", { name: property.name })
                      : t("realEstate.form.deleteAskRows", {
                          name: property.name,
                          count: property.rows,
                        })
                  }
                  busy={remove.isPending}
                  onDelete={() => {
                    remove.mutate(
                      { id: property.account_id, rows: property.rows },
                      { onSuccess: onClose },
                    );
                  }}
                />
                <ChangeError error={remove.error} />
              </Stack>
            </Box>
          )}
        </Stack>
      </form>
    </Modal>
  );
}

/** A hint under the field, so that two fields side by side stay level. */
const ORDER: ("label" | "input" | "description" | "error")[] = [
  "label",
  "input",
  "description",
  "error",
];
