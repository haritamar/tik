import { Checkbox, Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import { useRef } from "react";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../../api/client";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { sameBuilding } from "./landParcel";
import { ChangeError } from "./PropertyForm";
import type { SalesFile } from "./realEstateApi";

// The Tax Authority's deals export, downloaded by hand: reading it into the form of sales, and what
// there is to say and to ask about the file itself. What is asked of each sale is the form's.

/** Why the file couldn't be used, in words. */
export function salesFileReason(t: TFunction, details: Record<string, unknown>): string {
  const { reason, ...params } = details;
  return t(`realEstate.sales.file.invalid.${typeof reason === "string" ? reason : "other"}`, {
    ...params,
    defaultValue: t("realEstate.sales.file.invalid.other"),
  });
}

/** The questions about a file that wait for an answer before its sales are used. */
export type FileQuestion = "city" | "apart";

/** What a file asks about, for one property. */
export function questionsOf(file: SalesFile, propertyId: number): FileQuestion[] {
  const of = file.properties.find((p) => p.account_id === propertyId);
  return [
    ...(of?.same_city === false ? (["city"] as const) : []),
    ...(file.apart.length > 0 ? (["apart"] as const) : []),
  ];
}

function FileError({ error }: { error: unknown }) {
  const { t } = useTranslation();
  if (error instanceof ApiFailure && errorCode(error) === "sales_invalid")
    return (
      <Note tone="loss" role="alert">
        {t("realEstate.form.errors.sales_invalid")} {salesFileReason(t, error.details)}
      </Note>
    );
  return <ChangeError error={error} />;
}

export function SalesFileButton({
  reading,
  error,
  disabled,
  onChoose,
}: {
  reading: boolean;
  error: unknown;
  disabled: boolean;
  onChoose: (file: File) => void;
}) {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  return (
    <Stack gap={8} align="flex-start">
      <Text fz={14} c={token("muted")}>
        {t("realEstate.sales.file.hint")}
      </Text>
      <input
        ref={input}
        type="file"
        accept=".xls,.html,.htm"
        hidden
        aria-label={t("realEstate.sales.file.read")}
        onChange={(e) => {
          const file = e.currentTarget.files?.[0];
          e.currentTarget.value = "";
          if (file) onChoose(file);
        }}
      />
      <ActionButton loading={reading} disabled={disabled} onClick={() => input.current?.click()}>
        {t("realEstate.sales.file.read")}
      </ActionButton>
      <FileError error={error} />
    </Stack>
  );
}

export function SalesFileNotes({
  file,
  propertyId,
  landParcel,
  agreed,
  onAgree,
  onRemove,
}: {
  file: SalesFile;
  propertyId: number;
  /** The property's block, parcel and sub-parcel. */
  landParcel: string | null;
  agreed: ReadonlySet<FileQuestion>;
  onAgree: (question: FileQuestion, yes: boolean) => void;
  onRemove: () => void;
}) {
  const { t } = useTranslation();
  const of = file.properties.find((p) => p.account_id === propertyId);
  const near = file.sales.filter((s) => sameBuilding(s.land_parcel, landParcel)).length;
  const unread = file.sales.filter((s) => s.land_parcel == null).length;
  const said = [
    t("realEstate.sales.file.sales", { count: file.sales.length, rows: file.rows }),
    file.joined > 0 && t("realEstate.sales.file.joined", { count: file.joined }),
    file.left_out > 0 && t("realEstate.sales.file.leftOut", { count: file.left_out }),
    !file.counted && t("realEstate.sales.file.notCounted"),
    of?.other_street &&
      t("realEstate.sales.file.street", { street: file.street, own: of.street ?? "" }),
    of?.same_city === null && t("realEstate.sales.file.noCity"),
    landParcel === null
      ? t("realEstate.sales.file.noParcel")
      : near > 0
        ? t("realEstate.sales.file.building", { count: near })
        : unread < file.sales.length && t("realEstate.sales.file.noneInBuilding"),
    landParcel !== null && unread > 0 && t("realEstate.sales.file.parcelUnread", { count: unread }),
  ].filter((text) => typeof text === "string");
  const worded = {
    city: () =>
      t("realEstate.sales.file.city", { cities: file.cities.join(", "), own: of?.city ?? "" }),
    apart: () =>
      t("realEstate.sales.file.apart", {
        rows: file.apart
          .map((a) =>
            t("realEstate.sales.file.apartRow", { parcel: a.parcel, date: formatDate(a.day) }),
          )
          .join("; "),
      }),
  };
  return (
    <Note tone="soft">
      <Stack gap={6} role="group" aria-label={t("realEstate.sales.file.about")}>
        {said.map((text) => (
          <span key={text}>{text}</span>
        ))}
        {file.property_type && (
          <span>
            {t("realEstate.sales.file.searched")} <bdi>{file.property_type}</bdi>
          </span>
        )}
        {file.kinds.length > 0 && (
          <span>
            {t("realEstate.sales.file.kinds")}{" "}
            <bdi>{file.kinds.map((k) => `${k.kind} (${String(k.sales)})`).join(", ")}</bdi>.{" "}
            {t("realEstate.sales.file.kindsNote")}
          </span>
        )}
        {questionsOf(file, propertyId).map((q) => (
          <Checkbox
            key={q}
            label={worded[q]()}
            checked={agreed.has(q)}
            onChange={(e) => {
              onAgree(q, e.currentTarget.checked);
            }}
          />
        ))}
        <span>
          <ActionButton onClick={onRemove}>{t("realEstate.sales.file.remove")}</ActionButton>
        </span>
      </Stack>
    </Note>
  );
}
