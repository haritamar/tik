import { Box, Modal, Stack, Text, Textarea, useComputedColorScheme } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../api/client";
import { useLanguage } from "../i18n/LanguageProvider";
import { ActionButton, Note } from "../pages/dataPage/ui";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import { token } from "../theme/theme";
import { currentParams, currentRoute, type PickedElement } from "./capture";
import { type FeedbackIn, useAppVersion, useSendFeedback } from "./feedbackApi";
import type { Pointer } from "./Picker";

const MAX_NOTE = 5000;

function Row({ name, children }: { name: string; children: ReactNode }) {
  return (
    <Box style={{ display: "flex", gap: 8, fontSize: 14, minWidth: 0 }}>
      <dt style={{ color: token("muted"), flex: "none", minWidth: 84 }}>{name}</dt>
      <dd style={{ margin: 0, overflowWrap: "anywhere", minWidth: 0 }} dir="auto">
        {children}
      </dd>
    </Box>
  );
}

/** Everything but the note, as it will be saved (the note is added when it is sent). */
export function useCapture(element: PickedElement | null, pointer: Pointer, enabled: boolean) {
  const { current } = usePortfolio();
  const { language } = useLanguage();
  const theme = useComputedColorScheme("light");
  const version = useAppVersion(enabled);
  const route = currentRoute();
  const body: Omit<FeedbackIn, "note"> = {
    ...(current ? { portfolio_id: current.id } : {}),
    ...(element ? { element } : {}),
    route,
    params: currentParams(route),
    language,
    theme,
    viewport_w: Math.max(1, Math.round(window.innerWidth)),
    viewport_h: Math.max(1, Math.round(window.innerHeight)),
    pointer,
    ...(version ? { app_version: version } : {}),
  };
  return body;
}

/** The note's dialog: what will be saved, shown as it is, a field for the user's own words. */
export function FeedbackDialog({
  element,
  pointer,
  onClose,
}: {
  element: PickedElement | null;
  pointer: Pointer;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [note, setNote] = useState("");
  const send = useSendFeedback();
  const body = useCapture(element, pointer, true);
  const params = Object.entries(body.params ?? {});
  const text = note.trim();
  const sent = send.isSuccess;

  return (
    <Modal
      opened
      onClose={onClose}
      title={t("feedback.dialog.title")}
      size="lg"
      fullScreen={false}
      centered
    >
      {sent ? (
        <Stack gap={14}>
          <Note tone="gain" role="status">
            {t("feedback.dialog.sent")}
          </Note>
          <Box>
            <ActionButton primary onClick={onClose}>
              {t("feedback.dialog.close")}
            </ActionButton>
          </Box>
        </Stack>
      ) : (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (text !== "") send.mutate({ ...body, note: text });
          }}
        >
          <Stack gap={14}>
            <Textarea
              label={t("feedback.dialog.note")}
              description={t("feedback.dialog.warning")}
              value={note}
              onChange={(e) => {
                setNote(e.currentTarget.value);
              }}
              maxLength={MAX_NOTE}
              rows={5}
              required
              data-autofocus
            />
            <Box
              role="group"
              aria-label={t("feedback.dialog.saved")}
              style={{
                background: token("soft"),
                borderRadius: 12,
                padding: "10px 12px",
              }}
            >
              <Text fz={14} fw={600} mb={6}>
                {t("feedback.dialog.saved")}
              </Text>
              <Text fz={13} c={token("muted")} mb={8}>
                {t("feedback.dialog.savedNote")}
              </Text>
              <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: 4 }}>
                {element ? (
                  <>
                    <Row name={t("feedback.dialog.element")}>{element.role}</Row>
                    {element.label && <Row name={t("feedback.dialog.label")}>{element.label}</Row>}
                    {element.text && <Row name={t("feedback.dialog.text")}>{element.text}</Row>}
                    {element.key && <Row name={t("feedback.dialog.key")}>{element.key}</Row>}
                    {element.path && <Row name={t("feedback.dialog.path")}>{element.path}</Row>}
                  </>
                ) : (
                  <Row name={t("feedback.dialog.element")}>{t("feedback.dialog.wholePage")}</Row>
                )}
                <Row name={t("feedback.dialog.page")}>
                  {body.route}
                  {params.length > 0 && ` ?${params.map(([k, v]) => `${k}=${v}`).join("&")}`}
                </Row>
                <Row name={t("feedback.dialog.device")}>
                  {[
                    body.language,
                    body.theme,
                    `${String(body.viewport_w)}×${String(body.viewport_h)}`,
                    body.pointer,
                    body.app_version,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Row>
              </dl>
            </Box>
            {send.isError && (
              <Note tone="loss" role="alert">
                {send.error instanceof ApiFailure && send.error.code === "rebuild_in_progress"
                  ? t("feedback.dialog.busy")
                  : t("feedback.dialog.failed")}
              </Note>
            )}
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton primary type="submit" loading={send.isPending} disabled={text === ""}>
                {t("feedback.dialog.send")}
              </ActionButton>
              <ActionButton onClick={onClose}>{t("feedback.dialog.cancel")}</ActionButton>
            </Box>
          </Stack>
        </form>
      )}
    </Modal>
  );
}
