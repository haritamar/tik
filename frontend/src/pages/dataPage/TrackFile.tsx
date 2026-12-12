import { Box, Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../../api/client";
import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { type StagedFile, type TrackFile, useCommitTrackFile } from "./dataApi";
import { ActionButton, errorCode, Note } from "./ui";

// The public pension and gemel track files (Pensia-net and Gemel-net CSVs from data.gov.il, and
// Pensia-net's asset-mix XML), added by hand through the same upload as the reports. What comes
// back is a preview of its own (kind "tracks"), committed by its key. They are shared public
// data with no account or period to settle: a preview, then save or drop it.

/** The track files in an upload's results, as previews to show. */
export function trackFilesOf(results: StagedFile[]): TrackFile[] {
  return results.flatMap((r) => (r.kind === "tracks" && r.tracks ? [r.tracks] : []));
}

/** An error's reason in words: its parameters, with months as MM/YYYY and datasets by name. */
export function trackReasonText(t: TFunction, details: Record<string, unknown>): string {
  const { reason, ...params } = details;
  const key = typeof reason === "string" ? reason : "other";
  const words: Record<string, unknown> = { ...params };
  if (typeof params["month"] === "string" && /^\d{4}-\d{2}-\d{2}$/.test(params["month"])) {
    words["month"] = formatMonth(params["month"]);
  }
  for (const name of ["stored", "file"]) {
    const value = params[name];
    if (typeof value === "string") {
      words[name] = t(`data.tracks.dataset.${value}`, { defaultValue: value });
    }
  }
  return t(`data.tracks.invalid.${key}`, {
    ...words,
    defaultValue: t("data.tracks.invalid.other"),
  });
}

/** What a track file got wrong, in words: the error's reason, with what it names. */
export function trackFailureDetail(r: StagedFile, t: TFunction): string | undefined {
  if (r.error?.code !== "track_invalid") return undefined;
  return trackReasonText(t, r.error.details);
}

/** A month's first day, as MM/YYYY. */
export function formatMonth(iso: string): string {
  const match = /^(\d{4})-(\d{2})-\d{2}$/.exec(iso);
  if (!match) throw new Error(`not an ISO date: ${iso}`);
  return `${String(match[2])}/${String(match[1])}`;
}

function Fact({ children }: { children: string }) {
  return (
    <Text fz={14} c={token("muted")}>
      {children}
    </Text>
  );
}

/** One track file's preview: what it adds and replaces, and the button that saves it. */
export function TrackFileCard({ file, onClose }: { file: TrackFile; onClose: () => void }) {
  const { t } = useTranslation();
  const commit = useCommitTrackFile(file.key);
  const notAdmin = useNotAdmin(); // shared data: only the operator's admin saves it
  const saved = commit.data;
  const unused = file.dataset === "gemel"; // a pension's tracks are used, gemel's not yet
  const kind = `${file.file_type}_${file.dataset}`;
  const title = t(`data.tracks.title.${kind}`, { defaultValue: t("data.tracks.title.other") });
  const range = `${formatMonth(file.first_month)}–${formatMonth(file.last_month)}`;
  const entries = file.new + file.differing;
  const changes = entries + file.updated_tracks;
  const mix = file.file_type === "mix"; // what it changes of a stored track is its fund
  const trackWords = t(mix ? "data.tracks.saveFunds" : "data.tracks.saveTracks", {
    count: file.updated_tracks,
  });
  const entryWords = t("data.tracks.saveEntries", { count: entries });
  const saveLabel =
    entries > 0 && file.updated_tracks > 0
      ? t("data.tracks.saveBoth", { tracks: trackWords, entries: entryWords })
      : t("data.tracks.saveOne", { what: entries > 0 ? entryWords : trackWords });

  if (saved) {
    return (
      <Note tone="gain" role="status">
        <span aria-hidden="true">✓ </span>
        {t(mix ? "data.tracks.savedFunds" : "data.tracks.saved", {
          title,
          added: saved.new,
          replaced: saved.differing,
          updated: saved.updated_tracks,
        })}{" "}
        {unused && `${t("data.tracks.notUsed")} `}
        <button
          type="button"
          onClick={onClose}
          style={{ all: "unset", cursor: "pointer", textDecoration: "underline" }}
        >
          {t("data.tracks.close")}
        </button>
      </Note>
    );
  }
  return (
    <Box
      component="article"
      aria-label={t("data.tracks.fileLabel", { title })}
      style={{ border: `1px solid ${token("line")}`, borderRadius: 18, padding: 16 }}
    >
      <Stack gap={8}>
        <Text fw={600} fz={16}>
          {title}
        </Text>
        <Fact>{t("data.tracks.range", { range, count: file.months })}</Fact>
        <Fact>
          {`${t("data.tracks.tracks", { count: file.tracks, fresh: file.new_tracks })} ${t(
            "data.tracks.counts",
            { fresh: file.new, known: file.equal, differing: file.differing, count: file.rows },
          )}`}
        </Fact>
        {file.differing > 0 && (
          <Note tone="warn" role="alert">
            {t(file.first_differing_name ? "data.tracks.differs" : "data.tracks.differsNoName", {
              count: file.differing,
              name: file.first_differing_name,
              track: file.first_differing_track,
              month: file.first_differing_month ? formatMonth(file.first_differing_month) : "",
            })}
          </Note>
        )}
        {file.updated_tracks > 0 && (
          <Note tone="soft">
            {t(mix ? "data.tracks.updatedFunds" : "data.tracks.updated", {
              count: file.updated_tracks,
            })}
          </Note>
        )}
        {unused && <Fact>{t("data.tracks.notUsed")}</Fact>}
        {changes === 0 && <Note tone="soft">{t("data.tracks.nothingNew")}</Note>}
        {commit.isError && (
          <Note tone="loss" role="alert">
            {t(`data.errors.${errorCode(commit.error)}`, {
              defaultValue: t("data.errors.unknown"),
            })}
            {commit.error instanceof ApiFailure &&
            typeof commit.error.details["reason"] === "string"
              ? ` (${trackReasonText(t, commit.error.details)})`
              : ""}
          </Note>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {changes > 0 && notAdmin && <Note tone="soft">{t("data.sharedAdminOnly")}</Note>}
          {changes > 0 && !notAdmin && (
            <ActionButton
              primary
              loading={commit.isPending}
              onClick={() => {
                commit.mutate();
              }}
            >
              {saveLabel}
            </ActionButton>
          )}
          <ActionButton onClick={onClose}>
            {changes === 0 ? t("data.tracks.close") : t("data.tracks.discard")}
          </ActionButton>
        </Box>
      </Stack>
    </Box>
  );
}
