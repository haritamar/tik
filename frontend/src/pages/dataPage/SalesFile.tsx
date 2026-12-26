import { Box, Select, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useLocation } from "wouter";

import { token } from "../../theme/theme";
import { type SalesFile, useProperties } from "../realEstate/realEstateApi";
import { SalesDialog } from "../realEstate/SalesDialog";
import type { StagedFile } from "./dataApi";
import { ActionButton, Note } from "./ui";

// The Tax Authority's list of homes sold. It comes back read (kind "sales") and isn't kept: the
// user says which property it is for, and its sales open in that property's own form.

/** A sales file in an upload's results, with a key of its own: the same one can come twice. */
export interface SalesUpload {
  key: string;
  name: string;
  file: SalesFile;
}

export function salesFilesOf(results: StagedFile[]): SalesUpload[] {
  return results.flatMap((r) =>
    r.kind === "sales" && r.sales
      ? [{ key: crypto.randomUUID(), name: r.file_name, file: r.sales }]
      : [],
  );
}

export function SalesFileCard({
  upload,
  sentFile,
  onClose,
}: {
  upload: SalesUpload;
  /** The file that an assistant sent, if one did: it waits here until this saves or discards it. */
  sentFile?: number;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [, navigate] = useLocation();
  const { file, name } = upload;
  const properties = useProperties();
  const [chosen, setChosen] = useState(file.suggested);
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState(false);
  const property = properties.data?.find((p) => p.account_id === chosen);
  if (saved)
    return (
      <Note tone="gain" role="status">
        <span aria-hidden="true">✓ </span>
        {t("data.sales.saved", { name: property?.name ?? "" })}{" "}
        <Link to="/real-estate" style={{ color: token("link") }}>
          {t("data.sales.toPage")}
        </Link>
      </Note>
    );
  return (
    <Box
      component="article"
      aria-label={t("data.sales.title")}
      style={{ border: `1px solid ${token("line")}`, borderRadius: 18, padding: 16 }}
    >
      <Stack gap={10}>
        <Text fw={600} fz={16}>
          {t("data.sales.title")}
        </Text>
        <Text fz={14} c={token("muted")}>
          <bdi dir="ltr">{name}</bdi>
          {": "}
          {t("realEstate.sales.file.sales", { count: file.sales.length, rows: file.rows })}{" "}
          {t(sentFile === undefined ? "data.sales.nothingKept" : "data.sales.keptWaiting")}
        </Text>
        <Select
          label={t("data.sales.property")}
          description={t(file.suggested === null ? "data.sales.ask" : "data.sales.suggested")}
          data={file.properties.map((p) => ({ value: String(p.account_id), label: p.name }))}
          value={chosen === null ? null : String(chosen)}
          allowDeselect={false}
          maw={420}
          onChange={(id) => {
            setChosen(id === null ? null : Number(id));
          }}
        />
        {properties.isError && (
          <Note tone="loss" role="alert">
            {t("data.sales.loadError")}
          </Note>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          <ActionButton
            primary
            disabled={!property}
            onClick={() => {
              setOpen(true);
            }}
          >
            {t("data.sales.open")}
          </ActionButton>
          <ActionButton onClick={onClose}>{t("data.sales.discard")}</ActionButton>
        </Box>
      </Stack>
      {open && property && (
        <SalesDialog
          property={property}
          value={null}
          file={file}
          sentFile={sentFile ?? null}
          onEdit={() => {
            navigate("/real-estate");
          }}
          onSaved={() => {
            setSaved(true);
          }}
          onClose={() => {
            setOpen(false);
          }}
        />
      )}
    </Box>
  );
}
