import { Box, NativeSelect, Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import { type ReactNode, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { type SecurityNamer, useSecurityName } from "../../analytics/securityNames";
import { ApiFailure } from "../../api/client";
import { useNotAdmin } from "../../auth/useMe";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { salesFileReason } from "../realEstate/SalesFileNotes";
import {
  type PriceChoice,
  type PriceFile,
  type PriceGap,
  type StagedFile,
  useCommitPriceFile,
  usePreviewPriceFile,
  useUpload,
} from "./dataApi";
import { AssumedCurrency } from "./FileFailure";
import { NoteText } from "./Notice";
import { trackFailureDetail } from "./TrackFile";
import { ActionButton, errorCode, Note } from "./ui";

// A price history downloaded by hand: a fund's from Maya, or a bond's from TASE's site. It goes through the same upload as the
// reports; what comes back is a preview of its own (kind "prices"), committed by its key. Prices
// are market data, so there is no account or period to settle: a preview, then save or drop it.
// A bond's file doesn't say its security's number, so when tik can't tell which bond it is for, it asks.

export const MAYA_ACCEPTED = ".csv";

/** The preview of a price file, or the question which bond it is for. */
export type PriceUpload = PriceFile | PriceChoice;

/** The price files in an upload's results, as cards to show. */
export function priceFilesOf(results: StagedFile[]): PriceUpload[] {
  return results.flatMap((r) => r.prices ?? r.price_choice ?? []);
}

/** Where the words for a site are: a bond's file from TASE's has its own. */
export function siteWords(site: "maya" | "tase"): string {
  return site === "tase" ? "data.prices.tase" : "data.prices";
}

/** What a price file got wrong, in words: the error's reason, with the line it names. */
export function failureDetail(
  r: StagedFile,
  t: TFunction,
  nameOf: SecurityNamer,
): string | undefined {
  if (r.error?.code === "track_invalid") return trackFailureDetail(r, t);
  if (r.error?.code === "sales_invalid") return salesFileReason(t, r.error.details);
  if (r.error?.code !== "maya_invalid" && r.error?.code !== "tase_invalid") return undefined;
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
    if (reason === "fee_mismatch" || reason === "other_security") {
      const name = nameOf(details.security_id, String(details.name));
      return t(`data.prices.invalid.${reason}`, { name });
    }
    if (reason === "no_match" || reason === "which_security" || reason === "saved_elsewhere") {
      return t(`data.prices.invalid.${reason}`);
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
function PriceFileCard({
  file,
  gap: suggested,
  waits = false,
  onAnother,
  onClose,
}: {
  file: PriceFile;
  /** The suggestion the file was added for, to warn when the file doesn't cover its days. */
  gap?: PriceGap | undefined;
  /** An assistant sent it, and it waits on tik: closing the card discards it, and says so. */
  waits?: boolean;
  /** The person says it is another bond's: asks which. */
  onAnother: () => void;
  /** Takes the card away (dropped, or the saved message read). */
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  const name = nameOf(file.security_id, file.name);
  // A file for another security than the suggestion's says nothing of the suggestion's days.
  const gap = suggested?.security_id === file.security_id ? suggested : undefined;
  const words = siteWords(file.source === "tase_file" ? "tase" : "maya");
  const commit = useCommitPriceFile(file);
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
          {t(`${words}.title`, { name, number: file.tase_number })}
        </Text>
        {file.title && <Fact>{t("data.prices.tase.fileTitle", { title: file.title })}</Fact>}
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
            {t(`${words}.coverNone`, {
              gap: `${formatDate(gap.first)}–${formatDate(gap.last)}`,
              from: formatDate(gap.range_start),
              to: formatDate(gap.range_end),
            })}
          </Note>
        )}
        {gap && covers.kind === "partial" && (
          <Note tone="warn" role="alert">
            {t(`${words}.coverPartial`, {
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
          {(file.possible_securities ?? []).length > 0 && (
            <ActionButton disabled={commit.isPending} onClick={onAnother}>
              {t("data.prices.tase.another")}
            </ActionButton>
          )}
          <ActionButton onClick={onClose}>
            {!waits && (refused || file.new_days === 0)
              ? t("data.prices.close")
              : t("data.prices.discard")}
          </ActionButton>
        </Box>
      </Stack>
    </Box>
  );
}

/** The question which bond a file is for, when the person says it isn't the one tik found. */
function choiceOf(file: PriceFile): PriceChoice {
  return {
    key: file.key,
    title: file.title ?? "",
    first: file.first,
    last: file.last,
    rows: file.rows,
    securities: file.possible_securities ?? [],
  };
}

/** Asks which of the portfolio's bonds a file is for, then shows its preview for that one. */
function PriceChoiceCard({
  choice,
  gap,
  waits = false,
  notThis,
  onClose,
}: {
  choice: PriceChoice;
  gap?: PriceGap | undefined;
  waits?: boolean;
  /** The bond the person said it isn't. */
  notThis?: number;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  const preview = usePreviewPriceFile(choice.key);
  // Added from a bond's own suggestion, it is most likely that bond's.
  const suggested = choice.securities.find(
    (s) => s.security_id === gap?.security_id && s.security_id !== notThis,
  );
  const [chosen, setChosen] = useState(suggested ? String(suggested.security_id) : "");
  const [rejected, setRejected] = useState(notThis !== undefined);
  if (preview.data) {
    return (
      <PriceFileCard
        file={preview.data}
        gap={gap}
        waits={waits}
        onAnother={() => {
          setChosen("");
          setRejected(true);
          preview.reset();
        }}
        onClose={onClose}
      />
    );
  }
  return (
    <Box
      component="article"
      aria-label={t("data.prices.tase.which")}
      style={{ border: `1px solid ${token("line")}`, borderRadius: 18, padding: 16 }}
    >
      <Stack gap={8}>
        <Text fw={600} fz={16}>
          {t("data.prices.tase.which")}
        </Text>
        {choice.title && <Fact>{t("data.prices.tase.fileTitle", { title: choice.title })}</Fact>}
        <Fact>
          {t("data.prices.range", {
            range: `${formatDate(choice.first)}–${formatDate(choice.last)}`,
            count: choice.rows,
          })}
        </Fact>
        <Fact>{t(`data.prices.tase.${rejected ? "anotherWhy" : "whichWhy"}`)}</Fact>
        <NativeSelect
          label={t("data.prices.tase.whichLabel")}
          value={chosen}
          onChange={(e) => {
            setChosen(e.currentTarget.value);
          }}
          data={[
            { value: "", label: t("data.prices.tase.whichPick") },
            ...choice.securities.map((s) => ({
              value: String(s.security_id),
              label: `${nameOf(s.security_id, s.name)} (${s.tase_number})`,
            })),
          ]}
          size="md"
        />
        {preview.isError && (
          <Note tone="loss" role="alert">
            {refusal(preview.error, t, nameOf)}
          </Note>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          <ActionButton
            primary
            disabled={chosen === ""}
            loading={preview.isPending}
            onClick={() => {
              preview.mutate(Number(chosen));
            }}
          >
            {t("data.prices.tase.whichNext")}
          </ActionButton>
          <ActionButton onClick={onClose}>{t("data.prices.discard")}</ActionButton>
        </Box>
      </Stack>
    </Box>
  );
}

/** The card of one uploaded price file. */
export function PriceUploadCard({
  file,
  ...rest
}: {
  file: PriceUpload;
  waits?: boolean;
  /** The suggestion the file was added for, to warn when the file doesn't cover its days. */
  gap?: PriceGap | undefined;
  /** Takes the card away (dropped, or the saved message read). */
  onClose: () => void;
}) {
  const [another, setAnother] = useState(false);
  if ("securities" in file) return <PriceChoiceCard choice={file} {...rest} />;
  if (another)
    return <PriceChoiceCard choice={choiceOf(file)} notThis={file.security_id} {...rest} />;
  return (
    <PriceFileCard
      file={file}
      onAnother={() => {
        setAnother(true);
      }}
      {...rest}
    />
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
