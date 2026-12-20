import { Box, Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import { type ReactNode, useRef } from "react";
import { useTranslation } from "react-i18next";

import { type SecurityNamer, useSecurityName } from "../../analytics/securityNames";
import { ApiFailure } from "../../api/client";
import { useNotAdmin } from "../../auth/useMe";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { salesFileReason } from "../realEstate/SalesFileNotes";
import {
  type PriceFile,
  type PriceGap,
  type StagedFile,
  useCommitPriceFile,
  useUpload,
} from "./dataApi";
import { AssumedCurrency } from "./FileFailure";
import { NoteText } from "./Notice";
import { trackFailureDetail } from "./TrackFile";
import { ActionButton, errorCode, Note } from "./ui";

// A fund's price history downloaded by hand from Maya. It goes through the same upload as the
// reports; what comes back is a preview of its own (kind "prices"), committed by its key. Prices
// are market data, so there is no account or period to settle: a preview, then save or drop it.

export const MAYA_ACCEPTED = ".csv";

/** The price files in an upload's results, as previews to show. */
export function priceFilesOf(results: StagedFile[]): PriceFile[] {
  return results.flatMap((r) => (r.kind === "prices" && r.prices ? [r.prices] : []));
}

/** What a price file got wrong, in words: the error's reason, with the line it names. */
export function failureDetail(
  r: StagedFile,
  t: TFunction,
  nameOf: SecurityNamer,
): string | undefined {
  if (r.error?.code === "track_invalid") return trackFailureDetail(r, t);
  if (r.error?.code === "sales_invalid") return salesFileReason(t, r.error.details);
  if (r.error?.code !== "maya_invalid") return undefined;
  const { reason, ...params } = r.error.details;
  const key = typeof reason === "string" ? reason : "other";
  return t(`data.prices.invalid.${key}`, {
    ...params,
    ...(typeof params.name === "string" && { name: nameOf(params.security_id, params.name) }),
    defaultValue: t("data.prices.invalid.other"),
  });
}

/** Why saving was refused. The save also checks the file's days before the ones the preview
 * covers, so the answer names the day (or the fees) that disagrees. */
function refusal(error: unknown, t: TFunction, nameOf: SecurityNamer): ReactNode {
  const details = error instanceof ApiFailure ? error.details : {};
  if (errorCode(error) === "price_file_refused") {
    const { reason, count, day, file, stored, source } = details;
    if (reason === "assumed_currency") return <AssumedCurrency details={details} />;
    if (reason === "fee_mismatch") {
      const name = nameOf(details.security_id, String(details.name));
      return t("data.prices.invalid.fee_mismatch", { name });
    }
    if (reason === "mismatch" && typeof day === "string" && typeof source === "string") {
      return t("data.prices.mismatch", {
        count: Number(count),
        day: formatDate(day),
        file,
        stored,
        source: t(`data.prices.sources.${source}`, { defaultValue: source }),
      });
    }
  }
  return t(`data.errors.${errorCode(error)}`, { defaultValue: t("data.errors.unknown") });
}

function Fact({ children }: { children: string }) {
  return (
    <Text fz={14} c={token("muted")}>
      {children}
    </Text>
  );
}

/** How a file's days sit against the estimated days it was meant to make exact. */
export function coverage(
  file: { first: string; last: string },
  gap: { first: string; last: string },
): { kind: "none" } | { kind: "partial"; from: string; to: string } | { kind: "full" } {
  if (file.last < gap.first || file.first > gap.last) return { kind: "none" };
  if (file.first <= gap.first && file.last >= gap.last) return { kind: "full" };
  return {
    kind: "partial",
    from: file.first > gap.first ? file.first : gap.first,
    to: file.last < gap.last ? file.last : gap.last,
  };
}

/** One price file's preview: what it adds, what disagrees, and the button that saves it. */
export function PriceFileCard({
  file,
  gap,
  onClose,
}: {
  file: PriceFile;
  /** The suggestion the file was added for, to warn when the file doesn't cover its days. */
  gap?: PriceGap | undefined;
  /** Takes the card away (dropped, or the saved message read). */
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  const name = nameOf(file.security_id, file.name);
  const commit = useCommitPriceFile(file.key);
  const notAdmin = useNotAdmin(); // shared data: only the operator's admin saves it
  const refused = file.mismatches > 0;
  const saved = commit.data;
  const range = `${formatDate(file.first)}–${formatDate(file.last)}`;
  const mismatch = file.first_mismatch;
  const covers = gap ? coverage(file, gap) : { kind: "full" as const };

  if (saved) {
    return (
      <Note tone="gain" role="status">
        <span aria-hidden="true">✓ </span>
        {t("data.prices.saved", {
          count: saved.new_days,
          name,
          number: saved.tase_number,
        })}{" "}
        {(saved.estimated_replaced ?? 0) > 0 &&
          (saved.estimated_left === 0
            ? t("data.prices.allExact")
            : t("data.prices.replaced", { count: saved.estimated_replaced ?? 0 }))}{" "}
        {(saved.estimated_left ?? 0) > 0 &&
          t("data.prices.left", { count: saved.estimated_left ?? 0 })}{" "}
        {(saved.warnings ?? []).map((w, i) => (
          <span key={i}>
            <NoteText note={w} />{" "}
          </span>
        ))}
        <button
          type="button"
          onClick={onClose}
          style={{ all: "unset", cursor: "pointer", textDecoration: "underline" }}
        >
          {t("data.prices.close")}
        </button>
      </Note>
    );
  }
  return (
    <Box
      component="article"
      aria-label={t("data.prices.fileLabel", { name })}
      style={{ border: `1px solid ${token("line")}`, borderRadius: 18, padding: 16 }}
    >
      <Stack gap={8}>
        <Text fw={600} fz={16}>
          {t("data.prices.title", { name, number: file.tase_number })}
        </Text>
        <Fact>{t("data.prices.range", { range, count: file.rows })}</Fact>
        <Fact>
          {t("data.prices.counts", {
            fresh: file.new_days,
            known: file.already_stored,
            agree: file.agreeing_days,
          })}
        </Fact>
        {gap && covers.kind === "none" && (
          <Note tone="warn" role="alert">
            {t("data.prices.coverNone", {
              gap: `${formatDate(gap.first)}–${formatDate(gap.last)}`,
              from: formatDate(gap.range_start),
              to: formatDate(gap.range_end),
            })}
          </Note>
        )}
        {gap && covers.kind === "partial" && (
          <Note tone="warn" role="alert">
            {t("data.prices.coverPartial", {
              covered: `${formatDate(covers.from)}–${formatDate(covers.to)}`,
              gap: `${formatDate(gap.first)}–${formatDate(gap.last)}`,
              from: formatDate(gap.range_start),
              to: formatDate(gap.range_end),
            })}
          </Note>
        )}
        {(file.warnings ?? []).map((w, i) => (
          <Note key={i} tone="warn" role="alert">
            <NoteText note={w} />
          </Note>
        ))}
        {refused && mismatch && (
          <Note tone="loss" role="alert">
            {t("data.prices.mismatch", {
              count: file.mismatches,
              day: formatDate(mismatch.day),
              file: mismatch.file_price,
              stored: mismatch.stored_price,
              source: t(`data.prices.sources.${mismatch.source}`, {
                defaultValue: mismatch.source,
              }),
            })}
          </Note>
        )}
        {!refused && file.new_days === 0 && <Note tone="soft">{t("data.prices.nothingNew")}</Note>}
        {commit.isError && (
          <Note tone="loss" role="alert">
            {refusal(commit.error, t, nameOf)}
          </Note>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {!refused && file.new_days > 0 && notAdmin && (
            <Note tone="soft">{t("data.sharedAdminOnly")}</Note>
          )}
          {!refused && file.new_days > 0 && !notAdmin && (
            <ActionButton
              primary
              loading={commit.isPending}
              onClick={() => {
                commit.mutate();
              }}
            >
              {t("data.prices.save", { count: file.new_days })}
            </ActionButton>
          )}
          <ActionButton onClick={onClose}>
            {refused || file.new_days === 0 ? t("data.prices.close") : t("data.prices.discard")}
          </ActionButton>
        </Box>
      </Stack>
    </Box>
  );
}

/**
 * A button that takes a price file (the same upload as the Data page's reports). What comes
 * back is handed to `onFiles`: the previews, and the files that couldn't be used, with why.
 */
export function PriceUploadButton({
  label,
  onResults,
}: {
  label: string;
  onResults: (results: StagedFile[]) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const upload = useUpload();
  const { t } = useTranslation();
  return (
    <>
      <input
        ref={input}
        type="file"
        accept={MAYA_ACCEPTED}
        hidden
        aria-label={label}
        onChange={(e) => {
          const files = Array.from(e.currentTarget.files ?? []);
          e.currentTarget.value = "";
          if (files.length > 0) upload.mutate(files, { onSuccess: onResults });
        }}
      />
      <ActionButton loading={upload.isPending} onClick={() => input.current?.click()}>
        {label}
      </ActionButton>
      {upload.isPending && (
        <Text fz={14} c={token("muted")} role="status">
          {t("data.prices.reading")}
        </Text>
      )}
      {upload.isError && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(upload.error)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
    </>
  );
}
