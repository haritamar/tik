import { Box, Stack, Text } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso } from "../../analytics/dates";
import { useMe } from "../../auth/useMe";
import { ASSISTANTS_ID } from "../../connector/AssistantHint";
import {
  type Connection,
  useConnectionChanges,
  useConnections,
} from "../../connector/connectorApi";
import { PermissionLine, usePermissionLabel } from "../../connector/Permissions";
import { formatDate } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../common";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { AssistantChanges } from "./AssistantChanges";
import { AssistantSteps } from "./AssistantSteps";

// AI assistants (User interface: Settings): whether one is connected, how to connect one, and the
// person's own connections with what each may do. Works for viewers too: they are the person's own.
// Turning full details, or preparing data, on goes through the consent page again.

const TURN_OFF = {
  details: "settings.assistants.turnOffLabel",
  prepare: "settings.assistants.turnOffPrepareLabel",
  settings: "settings.assistants.turnOffSettingsLabel",
} as const;

/** The day of a timestamp in the browser's own calendar, as "today" is. */
const localDay = (timestamp: string) => todayIso(new Date(timestamp));
const day = (timestamp: string) => formatDate(localDay(timestamp));

/** The top of the card: which assistants are connected, the one used last first. */
function Status({ connections }: { connections: Connection[] }) {
  const { t } = useTranslation();
  if (connections.length === 0) return <Text fw={600}>{t("settings.assistants.empty")}</Text>;
  // One line for the same assistant connected to two portfolios, or from two computers.
  const latest = new Map<string, Connection>();
  for (const c of connections) {
    const key = JSON.stringify([c.name, c.host]);
    const seen = latest.get(key);
    if (!seen || (c.last_used_at ?? "") > (seen.last_used_at ?? "")) latest.set(key, c);
  }
  const list = [...latest.values()].sort((x, y) =>
    (y.last_used_at ?? "").localeCompare(x.last_used_at ?? ""),
  );
  return (
    <Stack gap={2}>
      {list.map((c) => {
        const used = c.last_used_at === null ? null : localDay(c.last_used_at);
        return (
          <Text key={c.id} fw={600} style={{ overflowWrap: "anywhere" }}>
            {t(
              used === null
                ? "settings.assistants.connectedUnused"
                : used === todayIso()
                  ? "settings.assistants.connectedToday"
                  : "settings.assistants.connectedUsed",
              { name: `\u2068${c.name}\u2069`, date: used === null ? "" : formatDate(used) },
            )}
          </Text>
        );
      })}
    </Stack>
  );
}

/** For a connection that may only read: what it can't do, and how to allow it. */
function ReadOnlyNote({ demo, role }: { demo: boolean; role: "manage" | "view" | undefined }) {
  const { t } = useTranslation();
  const label = usePermissionLabel();
  if (!demo && role === undefined) return null; // the portfolios are still loading
  const key = demo ? "readOnlyDemo" : role === "manage" ? "readOnly" : "readOnlyViewer";
  return <Note tone="soft">{t(`settings.assistants.${key}`, { prepare: label("prepare") })}</Note>;
}

function ConnectionRow({ connection }: { connection: Connection }) {
  const { t } = useTranslation();
  const label = usePermissionLabel();
  const { turnOff, disconnect } = useConnectionChanges();
  const [confirming, setConfirming] = useState(false);
  const isDemo = connection.portfolio_id === null;
  // Preparing and changing settings are offered to managers only: a viewer's connection never
  // shows them as missing, only one it has from before. Nothing in the demo can be either.
  const { portfolios } = usePortfolio();
  const role = portfolios.find((p) => p.id === connection.portfolio_id)?.role;
  const manager = role === "manage";
  const onlyReads = !connection.allowed.some((p) => p === "prepare" || p === "settings");
  const choices = (["details", "prepare", "settings"] as const).filter(
    (p) => p === "details" || (!isDemo && (manager || connection.allowed.includes(p))),
  );
  const busy = turnOff.isPending || disconnect.isPending;
  const error = turnOff.error ?? disconnect.error;
  return (
    <li
      data-fb="assistant-row"
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "14px 0",
        display: "flex",
        flexDirection: "column",
        gap: 10,
      }}
    >
      <Box style={{ display: "flex", flexDirection: "column", gap: 2 }}>
        <span style={{ fontWeight: 600 }}>
          <bdi>{connection.name}</bdi>
        </span>
        <span style={{ fontSize: 13, color: token("muted"), overflowWrap: "anywhere" }}>
          <bdi dir="ltr">{connection.host}</bdi>
        </span>
        <span style={{ fontSize: 13, color: token("muted") }}>
          {t("settings.assistants.portfolio", {
            name: isDemo ? t("connector.demo.name") : connection.portfolio_name,
          })}
          {" · "}
          {t("settings.assistants.allowedOn", { date: day(connection.agreed_at) })}
          {" · "}
          {connection.last_used_at === null
            ? t("settings.assistants.neverUsed")
            : t("settings.assistants.lastUsed", { date: day(connection.last_used_at) })}
        </span>
      </Box>
      {onlyReads && <ReadOnlyNote demo={isDemo} role={role} />}
      <Stack gap={2}>
        <Text fw={500}>{label("read", isDemo)}</Text>
        <PermissionLine permission="read" demo={isDemo} />
      </Stack>
      {choices.map((permission) => (
        <Stack key={permission} gap={4}>
          <Text fw={500}>{label(permission, isDemo)}</Text>
          <PermissionLine
            permission={permission}
            manager={manager && connection.allowed.includes("prepare")}
            others={connection.has_other_members}
            demo={isDemo}
          />
          {connection.allowed.includes(permission) ? (
            <Box>
              <ActionButton
                disabled={busy}
                aria-label={t(TURN_OFF[permission], { name: connection.name })}
                onClick={() => {
                  turnOff.mutate({ id: connection.id, permission });
                }}
              >
                {t("settings.assistants.turnOff")}
              </ActionButton>
            </Box>
          ) : (
            <Text fz={14} fw={500}>
              {t("settings.assistants.detailsOff")}
            </Text>
          )}
        </Stack>
      ))}
      {confirming ? (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span>{t("settings.assistants.confirm", { name: connection.name })}</span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                loading={disconnect.isPending}
                onClick={() => {
                  disconnect.mutate(connection.id, {
                    onSettled: () => {
                      setConfirming(false);
                    },
                  });
                }}
              >
                {t("settings.assistants.confirmYes")}
              </ActionButton>
              <ActionButton
                disabled={disconnect.isPending}
                onClick={() => {
                  setConfirming(false);
                }}
              >
                {t("settings.cancel")}
              </ActionButton>
            </Box>
          </Stack>
        </Note>
      ) : (
        <Box>
          <ActionButton
            disabled={busy}
            aria-label={t("settings.assistants.disconnectLabel", { name: connection.name })}
            onClick={() => {
              setConfirming(true);
            }}
          >
            {t("settings.assistants.disconnect")}
          </ActionButton>
        </Box>
      )}
      {error && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(error)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
    </li>
  );
}

/** Not on a local tik; on a server that takes no assistants, one sentence says so. */
export function AssistantsSection() {
  const { t } = useTranslation();
  const me = useMe().data;
  const address = me?.connector_address ?? null;
  const connections = useConnections(address !== null);
  if (!me || me.is_local) return null;
  const card = (children: ReactNode) => (
    <Card
      fb="assistants-settings"
      aria-labelledby="settings-assistants"
      id={ASSISTANTS_ID}
      tabIndex={-1}
      style={{ scrollMarginTop: 88 }}
    >
      <CardTitle id="settings-assistants">{t("settings.assistants.title")}</CardTitle>
      {children}
    </Card>
  );
  if (address === null) return card(<Text c={token("muted")}>{t("settings.assistants.off")}</Text>);
  const list = connections.data ?? [];
  return card(
    <>
      {connections.isPending ? (
        <CardSkeleton lines={1} />
      ) : connections.isError ? (
        <ErrorState retry={() => void connections.refetch()} />
      ) : (
        <Status connections={list} />
      )}
      <Text fz={14} c={token("muted")}>
        {t("settings.assistants.note")}
      </Text>
      <AssistantSteps address={address} />
      {list.length > 0 && (
        <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {list.map((c) => (
            <ConnectionRow key={c.id} connection={c} />
          ))}
        </ul>
      )}
      <Text fz={14} c={token("muted")}>
        {t("settings.assistants.stays")}
      </Text>
      <AssistantChanges />
    </>,
  );
}
