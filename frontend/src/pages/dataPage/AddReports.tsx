import { Box, Checkbox, Progress, Skeleton, Stack, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useQueryClient } from "@tanstack/react-query";
import { type DragEvent, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { isBusy } from "../../api/pendingImports";
import { formatDate } from "../../lib/format";
import { setTappedFile, useTapped, useTappedFile } from "../../push/tapped";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { ApproveReady, ApproveResult } from "./ApproveReady";
import { ConnectSources } from "./ConnectSources";
import { CutList } from "./CutList";
import {
  type Import,
  type TrackFile,
  useAccounts,
  useApproveReady,
  useDeclineKeptFile,
  useDiscardImport,
  usePendingImports,
  useStagedImports,
  useStagedPreviews,
  useUpload,
} from "./dataApi";
import { type FailureDetails, FileFailure } from "./FileFailure";
import { ImportCard, type Prepared } from "./ImportCard";
import { OPEN_CARDS } from "./importFlow";
import { failureDetail, priceFilesOf, type PriceUpload, PriceUploadCard } from "./PriceFile";
import { SalesFileCard, salesFilesOf, type SalesUpload } from "./SalesFile";
import { SentBy, SentFiles } from "./SentFiles";
import { TrackFileCard, trackFilesOf } from "./TrackFile";
import { ActionButton, errorCode, Note, Panel, revealLinked, SectionTitle, STAGED_ID } from "./ui";

// Add reports: a dropzone and a file button, then each staged file's steps. Staged files are
// listed from the API, so a file left half-way (or held for an answer) is picked up again here.

export const ACCEPTED = ".xls,.xlsx,.csv,.zip,.pdf,.xml";

interface Failure {
  file: string;
  code: string;
  detail?: string | undefined;
  details?: FailureDetails | undefined;
  // Hosted, a file tik couldn't read is held for a limited time and the user may decline.
  keep?: { errorId: number; days: number } | undefined;
}

function keepOf(details: Record<string, unknown> | undefined): Failure["keep"] {
  const { error_id: errorId, kept_days: days } = details ?? {};
  return typeof errorId === "number" && typeof days === "number" ? { errorId, days } : undefined;
}

// Asked once, on the failed file's own row: checked means keep it for the days named. Unchecking
// deletes it at once, and it is not asked about again.
function KeepFile({ errorId, days }: { errorId: number; days: number }) {
  const { t } = useTranslation();
  const decline = useDeclineKeptFile();
  const [declined, setDeclined] = useState(false);
  return (
    <Stack gap={4} mt={6}>
      <Checkbox
        size="xs"
        label={t("data.upload.keepFile", { count: days })}
        checked={!declined}
        disabled={declined || decline.isPending}
        onChange={() => {
          decline.mutate(errorId, {
            onSuccess: () => {
              setDeclined(true);
            },
          });
        }}
      />
      {declined && <Text fz={13}>{t("data.upload.keepFileDeclined")}</Text>}
      {decline.isError && <Text fz={13}>{t("data.upload.keepFileFailed")}</Text>}
    </Stack>
  );
}

// A file the worker couldn't read, from the server's list (so it is still here after a reload).
function FailedFile({ imp }: { imp: Import }) {
  const { t } = useTranslation();
  const discard = useDiscardImport(imp.id);
  const nameOf = useSecurityName();
  const error = imp.error;
  const detail = error
    ? failureDetail({ file_name: imp.file_name, kind: "report", staged: null, error }, t, nameOf)
    : undefined;
  const keep = keepOf(error?.details);
  return (
    <Note tone="loss" role="alert">
      <bdi dir="ltr" style={{ fontWeight: 600 }}>
        {imp.file_name}
      </bdi>
      {": "}
      <FileFailure
        code={error?.code ?? "internal_error"}
        detail={detail}
        details={error?.details}
      />
      {keep ? <KeepFile errorId={keep.errorId} days={keep.days} /> : null}
      {imp.sent_by && (
        <Box>
          <SentBy assistant={imp.sent_by.assistant} />
        </Box>
      )}
      <Box mt={6}>
        <ActionButton
          loading={discard.isPending}
          onClick={() => {
            discard.mutate();
          }}
        >
          {t("data.add.dismissFailed")}
        </ActionButton>
      </Box>
    </Note>
  );
}

// The files the worker has not finished: one line for the whole batch, however many there are.
function QueueProgress({
  counts,
  saving,
}: {
  counts: NonNullable<ReturnType<typeof usePendingImports>["data"]>["counts"];
  /** Files are being saved together: new files are read after them. */
  saving: boolean;
}) {
  const { t } = useTranslation();
  const waiting = counts.queued + counts.processing;
  if (waiting === 0) return null;
  const total =
    waiting + counts.ready + counts.needs_answer + counts.updating + counts.failed + counts.saving;
  const done = total - waiting;
  const label = t("data.add.queue", { done, total });
  return (
    <Stack gap={6} role="status">
      <Text fz={15} fw={600}>
        {label}
      </Text>
      <Progress.Root size="lg" radius="xl">
        <Progress.Section value={(100 * done) / total} aria-label={label} />
      </Progress.Root>
      <Text fz={14} c={token("muted")}>
        {saving ? t("data.add.queueAfterSaving") : t("data.add.queueNote")}
      </Text>
    </Stack>
  );
}

function UploadIcon() {
  return (
    <svg
      width="36"
      height="36"
      viewBox="0 0 24 24"
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M12 16V4M7 9l5-5 5 5" />
      <path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3" />
    </svg>
  );
}

/** Goes to the file that a link from an assistant named, once its portfolio is the one shown and the
 * list was read since. One that doesn't wait any more is dropped: the page says what does. */
function useLinkedFile() {
  const client = useQueryClient();
  const portfolio = useTapped();
  const file = useTappedFile();
  const { data, dataUpdatedAt, refetch } = usePendingImports();
  const ready = file !== null && portfolio === null;
  useEffect(() => {
    if (ready) void refetch();
  }, [ready, refetch]);
  useEffect(() => {
    if (!ready || data === undefined || dataUpdatedAt < file.at) return;
    setTappedFile(null);
    if (data.imports.some((imp) => imp.id === file.id && imp.status === "staged"))
      revealLinked(file.id, () => client.isFetching() === 0);
  }, [ready, file, data, dataUpdatedAt, client]);
}

const SAVED = {
  rows: "data.add.savedRows",
  values: "data.add.savedValues",
  sales: "data.add.savedSales",
  mortgage: "data.add.savedMortgage",
} as const;

export function AddReports() {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const input = useRef<HTMLInputElement>(null);
  const upload = useUpload();
  const staged = useStagedImports();
  const pending = usePendingImports();
  const previews = useStagedPreviews();
  const approval = useApproveReady();
  const accounts = useAccounts();
  useLinkedFile();
  const [failures, setFailures] = useState<Failure[]>([]);
  // What was saved here: `source` is the document of what an assistant prepared (no file), rows,
  // a property's values, similar sales or a mortgage's document (`what`).
  const [saved, setSaved] = useState<{ imp: Import; source: string | null; what: Prepared }[]>([]);
  // A price history (a fund's from Maya, a bond's from TASE's site) takes the same drop: its preview is a card of its own.
  const [priceFiles, setPriceFiles] = useState<PriceUpload[]>([]);
  // So do the public pension and gemel track files (Pensia-net, Gemel-net).
  const [trackFiles, setTrackFiles] = useState<TrackFile[]>([]);
  // And the Tax Authority's list of homes sold, for an estimate of a property.
  const [salesFiles, setSalesFiles] = useState<SalesUpload[]>([]);
  const [dragging, setDragging] = useState(false);

  const send = (files: File[]) => {
    if (files.length === 0) return;
    setFailures([]);
    upload.mutate(files, {
      onSuccess: (results) => {
        setFailures(
          results.flatMap((r) =>
            r.error
              ? [
                  {
                    file: r.file_name,
                    code: r.error.code,
                    detail: failureDetail(r, t, nameOf),
                    details: r.error.details,
                    keep: keepOf(r.error.details),
                  },
                ]
              : [],
          ),
        );
        setPriceFiles((prev) => [...priceFilesOf(results), ...prev]);
        setTrackFiles((prev) => [...trackFilesOf(results), ...prev]);
        setSalesFiles((prev) => [...salesFilesOf(results), ...prev]);
      },
    });
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    send(Array.from(e.dataTransfer.files));
  };

  const accountName = (id: number | null) =>
    accounts.data?.find((a) => a.id === id)?.display_name ?? "";

  // A file whose preview is being recomputed isn't ready yet: it waits like the ones that ask.
  const ready = previews.imports.filter(
    (imp) => imp.preview?.ready && !imp.preview_outdated && !imp.in_run,
  );
  const failedFiles = (pending.data?.imports ?? []).filter((imp) => imp.status === "failed");
  const readyIds = new Set(ready.map((imp) => imp.id));
  const list = staged.data ?? [];
  const compact = list.length > OPEN_CARDS;
  // In a long list the few files that need something come first.
  const listed = compact
    ? [...list].sort((a, b) => Number(readyIds.has(a.id)) - Number(readyIds.has(b.id)))
    : list;

  return (
    <Panel labelledBy="add-title" fb="add-reports">
      <SectionTitle id="add-title" title={t("data.add.title")} note={t("data.add.note")} />
      <Box
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => {
          setDragging(false);
        }}
        onDrop={onDrop}
        data-testid="dropzone"
        style={{
          border: `2px dashed ${token(dragging ? "accent" : "line")}`,
          borderRadius: 18,
          background: token(dragging ? "accent-soft" : "soft"),
          padding: "28px 16px",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          gap: 12,
          textAlign: "center",
        }}
      >
        <Box c={token("accent")}>
          <UploadIcon />
        </Box>
        <Text fz={17} fw={600}>
          {phone ? t("data.add.dropTitlePhone") : t("data.add.dropTitle")}
        </Text>
        <Text fz={14} c={token("muted")} maw={560} lh={1.5}>
          {t("data.add.formats")} {t("data.add.pricesHint")} {t("data.add.tracksHint")}{" "}
          {t("data.add.salesHint")}
        </Text>
        <input
          ref={input}
          type="file"
          multiple
          accept={ACCEPTED}
          hidden
          aria-label={t("data.add.pick")}
          onChange={(e) => {
            send(Array.from(e.currentTarget.files ?? []));
            e.currentTarget.value = "";
          }}
        />
        <ActionButton primary loading={upload.isPending} onClick={() => input.current?.click()}>
          {t("data.add.pick")}
        </ActionButton>
        {upload.progress && upload.progress.count > 1 && (
          <Text fz={14}>{t("data.add.sending", upload.progress)}</Text>
        )}
      </Box>

      <ConnectSources />

      {upload.isError && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(upload.error)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
      <CutList>
        {failures.map((f, i) => (
          <Note key={`${String(i)}:${f.file}`} tone="loss" role="alert">
            <bdi dir="ltr" style={{ fontWeight: 600 }}>
              {f.file}
            </bdi>
            {": "}
            <FileFailure code={f.code} detail={f.detail} details={f.details} />
            {f.keep ? <KeepFile errorId={f.keep.errorId} days={f.keep.days} /> : null}
          </Note>
        ))}
      </CutList>
      <CutList>
        {failedFiles.map((imp) => (
          <FailedFile key={imp.id} imp={imp} />
        ))}
      </CutList>
      {pending.isError && pending.data && (
        <Note tone="loss" role="status">
          {isBusy(pending.error) ? t("data.add.busy") : t("data.add.loadError")}
        </Note>
      )}
      {pending.data && <QueueProgress counts={pending.data.counts} saving={approval.running} />}
      {priceFiles.map((file) => (
        <PriceUploadCard
          key={file.key}
          file={file}
          onClose={() => {
            setPriceFiles((prev) => prev.filter((f) => f.key !== file.key));
          }}
        />
      ))}
      {trackFiles.map((file) => (
        <TrackFileCard
          key={file.key}
          file={file}
          onClose={() => {
            setTrackFiles((prev) => prev.filter((f) => f.key !== file.key));
          }}
        />
      ))}
      {salesFiles.map((upload_) => (
        <SalesFileCard
          key={upload_.key}
          upload={upload_}
          onClose={() => {
            setSalesFiles((prev) => prev.filter((f) => f.key !== upload_.key));
          }}
        />
      ))}
      <SentFiles />
      {saved.map(({ imp, source, what }) => (
        <Note key={imp.id} tone="gain" role="status">
          <span aria-hidden="true">✓ </span>
          {source !== null ? (
            <>
              {t(SAVED[what], {
                account: accountName(imp.account_id),
              })}{" "}
              <bdi dir="auto" style={{ overflowWrap: "anywhere" }}>
                {source}
              </bdi>
            </>
          ) : imp.report_kind === "holdings" && imp.as_of ? (
            t("data.add.savedHoldings", {
              file: imp.file_name,
              account: accountName(imp.account_id),
              date: formatDate(imp.as_of),
            })
          ) : imp.period_to ? (
            t("data.add.saved", {
              file: imp.file_name,
              account: accountName(imp.account_id),
              date: formatDate(imp.period_to),
            })
          ) : (
            t("data.add.savedPlain", { file: imp.file_name })
          )}
        </Note>
      ))}

      {approval.error && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(approval.error)}`, {
            defaultValue: t("data.errors.unknown"),
          })}
        </Note>
      )}
      <ApproveResult
        run={approval.run}
        running={approval.running}
        waiting={new Set(list.map((imp) => imp.id))}
      />

      {staged.isLoading ? (
        <Skeleton h={120} radius={14} />
      ) : staged.isError && !staged.data ? (
        <Note tone="loss" role="alert">
          {isBusy(staged.error) ? t("data.add.busy") : t("data.add.loadError")}
        </Note>
      ) : (
        list.length > 0 && (
          <Box
            id={STAGED_ID}
            role="group"
            aria-labelledby="staged-title"
            tabIndex={-1}
            style={{
              border: `1px solid ${token("line")}`,
              borderRadius: 18,
              padding: 16,
              scrollMarginTop: 88,
            }}
          >
            <Stack gap={14}>
              <SectionTitle
                id="staged-title"
                order={3}
                title={t("data.add.previewTitle")}
                note={t("data.add.previewNote", { count: list.length })}
              />
              {previews.isLoading && compact && !approval.running ? (
                <Text fz={14} c={token("muted")}>
                  {t("data.add.checking")}
                </Text>
              ) : (
                <ApproveReady
                  ready={ready}
                  waiting={previews.imports.length - ready.length}
                  run={approval.run}
                  running={approval.running}
                  disabled={upload.running}
                  onApprove={() => {
                    approval.approve(ready);
                  }}
                />
              )}
              <Stack gap={compact ? 6 : 14}>
                {listed.map((imp) => (
                  <ImportCard
                    key={imp.id}
                    imp={imp}
                    canManage
                    compact={compact}
                    busy={approval.running}
                    onCommitted={(done, source, what) => {
                      setSaved((prev) => [{ imp: done, source, what }, ...prev]);
                    }}
                  />
                ))}
              </Stack>
            </Stack>
          </Box>
        )
      )}
    </Panel>
  );
}
