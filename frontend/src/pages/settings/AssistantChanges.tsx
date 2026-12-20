import { Box, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { formatDate } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { CardSkeleton, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { type AssistantChange, useAssistantChanges, useUndoChange } from "./settingsApi";

// What members' assistants changed at once in this portfolio's accounts (docs/plan/21, "Settings
// changed directly"): each with "Undo", for a manager, while nothing changed it since.

/** A name in a sentence, kept apart from the text's direction. */
const isolate = (text: string) => `\u2068${text}\u2069`;

function ChangeRow({ change, canManage }: { change: AssistantChange; canManage: boolean }) {
  const { t } = useTranslation();
  const undo = useUndoChange();
  const { setting } = change;
  const said = (value: string | null): string => {
    if (setting === "name") return isolate(value ?? "");
    return value === null ? t("settings.assistants.changes.detected") : t(`data.cadence.${value}`);
  };
  const what = t(`settings.assistants.changes.${setting}`, {
    account: isolate(change.account_name),
    from: said(change.old_value),
    to: said(change.new_value),
  });
  const who = change.mine
    ? isolate(change.assistant ?? "")
    : change.sender === null
      ? t("settings.assistants.changes.anyone")
      : t("settings.assistants.changes.theirs", { name: isolate(change.sender) });
  return (
    <li
      data-fb="assistant-change"
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "12px 0",
        display: "flex",
        flexWrap: "wrap",
        gap: 10,
        alignItems: "center",
      }}
    >
      <Box style={{ flex: "1 1 220px", minWidth: 0, overflowWrap: "anywhere" }}>
        <Text fz={15}>{what}</Text>
        <Text fz={13} c={token("muted")}>
          {who} · {formatDate(change.changed_at.slice(0, 10))}
        </Text>
      </Box>
      {change.can_undo ? (
        canManage && (
          <ActionButton
            loading={undo.isPending}
            aria-label={t("settings.assistants.changes.undoLabel", { what })}
            onClick={() => {
              undo.mutate(change.id);
            }}
          >
            {t("settings.assistants.changes.undo")}
          </ActionButton>
        )
      ) : (
        <Text fz={14} c={token("muted")}>
          {t(`settings.assistants.changes.${change.undone_at === null ? "since" : "undone"}`)}
        </Text>
      )}
      {undo.isError && (
        <Box style={{ flexBasis: "100%" }}>
          <Note tone="loss" role="alert">
            {t(`data.errors.${errorCode(undo.error)}`, { defaultValue: t("data.errors.unknown") })}
          </Note>
        </Box>
      )}
    </li>
  );
}

/** Nothing at all until an assistant changed something in the portfolio shown. */
export function AssistantChanges() {
  const { t } = useTranslation();
  const { current } = usePortfolio();
  const { canManage } = usePortfolioScope();
  const changes = useAssistantChanges();
  if (!current) return null;
  if (changes.isPending) return <CardSkeleton lines={2} />;
  if (changes.data?.length === 0) return null;
  let body;
  if (changes.isError) body = <ErrorState retry={() => void changes.refetch()} />;
  else
    body = (
      <ul
        aria-labelledby="settings-assistant-changes"
        // A long list scrolls in its own place.
        style={{ listStyle: "none", margin: 0, padding: 0, maxHeight: 420, overflowY: "auto" }}
      >
        {changes.data.map((c) => (
          <ChangeRow key={c.id} change={c} canManage={canManage} />
        ))}
      </ul>
    );
  return (
    <Stack gap={4}>
      <Text id="settings-assistant-changes" component="h3" fw={600} m={0}>
        {t("settings.assistants.changes.title", { name: isolate(current.name) })}
      </Text>
      {body}
    </Stack>
  );
}
