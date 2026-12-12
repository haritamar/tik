import { Box, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { formatDate } from "../lib/format";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../pages/common";
import { ActionButton } from "../pages/dataPage/ui";
import { token } from "../theme/theme";
import { type ErrorItem, type FeedbackItem, useDeleteFeedback, useMyFeedback } from "./feedbackApi";
import { FeedbackButton } from "./FeedbackButton";

// Settings, "Your feedback": the user's own notes with where each stands, and the errors their
// actions caused as plain kinds. Only open notes can be taken back.

const day = (iso: string): string => formatDate(iso.slice(0, 10));

function Item({ item }: { item: FeedbackItem }) {
  const { t } = useTranslation();
  const remove = useDeleteFeedback();
  return (
    <li
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 6,
        padding: "12px 14px",
        background: token("soft"),
        borderRadius: 12,
      }}
    >
      <Text fz={13} c={token("muted")}>
        {day(item.created_at)}
      </Text>
      <Text fz={15} dir="auto" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
        {item.note}
      </Text>
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
        <Text fz={14} fw={600}>
          {t(`feedback.mine.status.${item.status}`)}
          {item.status === "done" && item.closed_on
            ? ` · ${t("feedback.mine.fixedOn", { date: formatDate(item.closed_on) })}`
            : ""}
        </Text>
        {item.status === "open" && (
          <ActionButton
            size="compact-sm"
            mih={36}
            loading={remove.isPending}
            aria-label={t("feedback.mine.deleteLabel", { date: day(item.created_at) })}
            onClick={() => {
              remove.mutate(item.id);
            }}
          >
            {t("feedback.mine.delete")}
          </ActionButton>
        )}
      </Box>
      {item.status === "wont_fix" && item.reply && (
        <Text fz={14} dir="auto" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
          <b>{t("feedback.mine.reply")}</b> {item.reply}
        </Text>
      )}
      {remove.isError && (
        <Text fz={14} c={token("loss")} role="alert">
          {t("feedback.mine.deleteFailed")}
        </Text>
      )}
    </li>
  );
}

function Problem({ error }: { error: ErrorItem }) {
  const { t } = useTranslation();
  return (
    <li style={{ padding: "10px 14px", background: token("soft"), borderRadius: 12 }}>
      <Text fz={15}>
        {t(`feedback.mine.errors.${error.kind}`)}
        {error.status === "done" && ` ${t("feedback.mine.errorFixed")}`}
        {error.status === "wont_fix" && ` ${t("feedback.mine.errorWontFix")}`}
      </Text>
      <Text fz={13} c={token("muted")}>
        {day(error.last_seen)}
      </Text>
    </li>
  );
}

export function MyFeedbackSection() {
  const { t } = useTranslation();
  const mine = useMyFeedback();
  const items = mine.data?.feedback ?? [];
  const errors = mine.data?.errors ?? [];
  return (
    <Card fb="my-feedback-settings" aria-labelledby="settings-feedback">
      <Stack gap={4}>
        <CardTitle id="settings-feedback">{t("feedback.mine.title")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("feedback.mine.note")}
        </Text>
      </Stack>
      <Box>
        <FeedbackButton
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 8,
            minHeight: 44,
            padding: "0 16px",
            borderRadius: 12,
            border: `1px solid ${token("line")}`,
            background: token("card"),
            color: token("text"),
            fontSize: 15,
          }}
        />
      </Box>
      {mine.isLoading && <CardSkeleton lines={2} />}
      {mine.isError && (
        <ErrorState
          retry={() => {
            void mine.refetch();
          }}
        />
      )}
      {mine.isSuccess && items.length === 0 && errors.length === 0 && (
        <Text fz={14} c={token("muted")}>
          {t("feedback.mine.empty")}
        </Text>
      )}
      {items.length > 0 && (
        <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 8 }}>
          {items.map((item) => (
            <Item key={item.id} item={item} />
          ))}
        </ul>
      )}
      {errors.length > 0 && (
        <Stack gap={8}>
          <Text fz={14} fw={600}>
            {t("feedback.mine.errorsTitle")}
          </Text>
          <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 8 }}>
            {errors.map((error) => (
              <Problem key={error.id} error={error} />
            ))}
          </ul>
        </Stack>
      )}
    </Card>
  );
}
