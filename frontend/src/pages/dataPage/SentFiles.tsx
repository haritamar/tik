import { Box, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { token } from "../../theme/theme";
import { Said } from "./addedParts";
import {
  type SentFile,
  type StagedFile,
  useDiscardSentFile,
  useReadSentFile,
  useSentFiles,
} from "./dataApi";
import { FileFailure } from "./FileFailure";
import { failureDetail, priceFilesOf, PriceUploadCard } from "./PriceFile";
import { SalesFileCard, salesFilesOf } from "./SalesFile";
import { ActionButton, errorCode, Note } from "./ui";

// The price files and lists of homes sold that an assistant sent (docs/plan/21, "An original
// file"). They make no import, so they wait in a list of their own; opened, each is the card that
// the same file gets when the person adds it. A report that one sent is in the list of files.

/** Who sent a file, or asked tik to fetch it, under its name. */
export function SentBy({
  assistant,
  fetched = false,
}: {
  assistant: string | null;
  fetched?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <span style={{ fontSize: 13, color: token("muted"), overflowWrap: "anywhere" }}>
      {assistant === null ? (
        t(fetched ? "data.sent.fetchedForAnon" : "data.sent.byAnon")
      ) : (
        <Said>{t(fetched ? "data.sent.fetchedFor" : "data.sent.by", { assistant })}</Said>
      )}
    </span>
  );
}

function SentFileLine({ file, onOpen }: { file: SentFile; onOpen: (read: StagedFile) => void }) {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  const read = useReadSentFile(file.id);
  const discard = useDiscardSentFile();
  const failed = read.data?.error;
  const broken = read.error ?? discard.error;
  return (
    <Box
      component="article"
      aria-label={file.file_name}
      style={{
        border: `1px solid ${token("line")}`,
        borderRadius: 18,
        padding: 16,
        display: "flex",
        flexDirection: "column",
        gap: 8,
      }}
    >
      <bdi dir="ltr" style={{ fontWeight: 600, fontSize: 15, overflowWrap: "anywhere" }}>
        {file.file_name}
      </bdi>
      <SentBy assistant={file.assistant} />
      <Text fz={14} c={token("muted")}>
        {t(`data.sent.${file.kind}`)}
      </Text>
      {read.data && failed && (
        <Note tone="loss" role="alert">
          <FileFailure
            code={failed.code}
            detail={failureDetail(read.data, t, nameOf)}
            details={failed.details}
          />
        </Note>
      )}
      {broken && (
        <Note tone="loss" role="alert">
          {errorCode(broken) === "sent_file_not_found"
            ? t("data.sent.gone")
            : t(`data.errors.${errorCode(broken)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
        <ActionButton
          primary
          loading={read.isPending}
          disabled={discard.isPending}
          onClick={() => {
            read.mutate(undefined, {
              onSuccess: (found) => {
                if (!found.error) onOpen(found);
              },
            });
          }}
        >
          {t("data.sent.open")}
        </ActionButton>
        <ActionButton
          loading={discard.isPending}
          disabled={read.isPending}
          onClick={() => {
            discard.mutate(file.id);
          }}
        >
          {t("data.sent.discard")}
        </ActionButton>
      </Box>
    </Box>
  );
}

export function SentFiles() {
  const sent = useSentFiles();
  const discard = useDiscardSentFile();
  // Kept here once opened: a saved one leaves the list, and its card still says what was saved.
  const [opened, setOpened] = useState<{ id: number; read: StagedFile }[]>([]);
  const waiting = sent.data ?? [];
  const isOpen = new Set(opened.map((o) => o.id));
  /** The card's own button: one that still waits is discarded, a saved one only leaves the page. */
  const close = (id: number) => {
    setOpened((prev) => prev.filter((o) => o.id !== id));
    if (waiting.some((f) => f.id === id)) discard.mutate(id);
  };
  return (
    <>
      {opened.flatMap(({ id, read }) => [
        ...priceFilesOf([read]).map((file) => (
          <PriceUploadCard
            key={id}
            file={file}
            waits
            onClose={() => {
              close(id);
            }}
          />
        )),
        ...salesFilesOf([read]).map((upload) => (
          <SalesFileCard
            key={id}
            upload={upload}
            sentFile={id}
            onClose={() => {
              close(id);
            }}
          />
        )),
      ])}
      {waiting
        .filter((f) => !isOpen.has(f.id))
        .map((file) => (
          <SentFileLine
            key={file.id}
            file={file}
            onOpen={(read) => {
              setOpened((prev) => [{ id: file.id, read }, ...prev]);
            }}
          />
        ))}
    </>
  );
}
