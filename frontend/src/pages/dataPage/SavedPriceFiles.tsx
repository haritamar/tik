import { Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { useNotAdmin } from "../../auth/useMe";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import {
  type SavedPriceFile,
  usePortfolioScope,
  usePriceFileDetails,
  useSavedPriceFiles,
  useTakeBackPriceFile,
} from "./dataApi";
import { ActionButton, ErrorNote, Note, Panel, SectionTitle } from "./ui";

// The bonds' price files from TASE's site that this portfolio saved. Such a file has no security
// number, so one can be saved for the wrong bond: here an admin (prices are shared) takes it back.

function SavedFile({ file, onTakenBack }: { file: SavedPriceFile; onTakenBack: () => void }) {
  const { t } = useTranslation();
  const name = useSecurityName()(file.security_id, file.name);
  const [asking, setAsking] = useState(false);
  // What the file calls itself, and its days: they tell a wrong one. Read only when asked.
  const details = usePriceFileDetails(file.key, asking);
  const takeBack = useTakeBackPriceFile(file.key);
  const label = t("data.prices.savedFiles.takeBackLabel", { name });
  return (
    <li
      style={{
        listStyle: "none",
        background: token("soft"),
        borderRadius: 14,
        padding: "12px 14px",
        display: "flex",
        flexDirection: "column",
        gap: 8,
      }}
    >
      <Stack gap={2}>
        <Text fw={600} fz={15}>
          {t("data.prices.savedFiles.bond", { name, number: file.tase_number ?? "" })}
        </Text>
        <Text fz={14} c={token("muted")}>
          {t("data.prices.savedFiles.savedOn", { date: formatDate(file.saved_at.slice(0, 10)) })}
        </Text>
      </Stack>
      {asking ? (
        <Stack gap={8} role="group" aria-label={label}>
          {details.isPending && (
            <Text fz={14} c={token("muted")} role="status">
              {t("data.prices.reading")}
            </Text>
          )}
          {details.isError && <Text fz={14}>{t("data.prices.savedFiles.noDetails")}</Text>}
          {details.data?.title && (
            <Text fz={14}>{t("data.prices.tase.fileTitle", { title: details.data.title })}</Text>
          )}
          {details.data && (
            <Text fz={14}>
              {t("data.prices.range", {
                range: `${formatDate(details.data.first)}–${formatDate(details.data.last)}`,
                count: details.data.rows,
              })}
            </Text>
          )}
          <Text fz={15}>{t("data.prices.savedFiles.confirm", { name })}</Text>
          <ErrorNote error={takeBack.error} />
          <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
            <ActionButton
              primary
              color="red"
              disabled={details.isPending}
              loading={takeBack.isPending}
              onClick={() => {
                takeBack.mutate(undefined, { onSuccess: onTakenBack });
              }}
            >
              {t("data.prices.savedFiles.yes")}
            </ActionButton>
            <ActionButton
              disabled={takeBack.isPending}
              onClick={() => {
                takeBack.reset();
                setAsking(false);
              }}
            >
              {t("data.prices.savedFiles.keep")}
            </ActionButton>
          </div>
        </Stack>
      ) : (
        <div>
          <ActionButton
            aria-label={label}
            onClick={() => {
              setAsking(true);
            }}
          >
            {t("data.prices.savedFiles.takeBack")}
          </ActionButton>
        </div>
      )}
    </li>
  );
}

/** The saved files, for who may take one back; nothing while there are none. */
export function SavedPriceFilesSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin();
  const mayTakeBack = canManage && !notAdmin;
  const files = useSavedPriceFiles(mayTakeBack);
  const [takenBack, setTakenBack] = useState(false);
  const list = files.data ?? [];
  if (!mayTakeBack || (list.length === 0 && !takenBack)) return null;
  return (
    <Panel labelledBy="price-files-title" fb="saved-price-files">
      <SectionTitle
        id="price-files-title"
        title={t("data.prices.savedFiles.title")}
        note={t("data.prices.savedFiles.note")}
      />
      {takenBack && (
        <Note tone="gain" role="status">
          <span aria-hidden="true">✓ </span>
          {t("data.prices.savedFiles.done")}
        </Note>
      )}
      <ul style={{ margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: 10 }}>
        {list.map((f) => (
          <SavedFile
            key={f.key}
            file={f}
            onTakenBack={() => {
              setTakenBack(true);
            }}
          />
        ))}
      </ul>
    </Panel>
  );
}
