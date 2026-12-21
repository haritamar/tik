import { Box, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { useMe } from "../../auth/useMe";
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

// AI assistants (User interface: Settings): the address to give an assistant, and the person's
// own connections with what each may do. Works for viewers too: they are the person's own.
// Turning full details, or preparing data, on goes through the consent page again.

const TURN_OFF = {
  details: "settings.assistants.turnOffLabel",
  prepare: "settings.assistants.turnOffPrepareLabel",
  settings: "settings.assistants.turnOffSettingsLabel",
} as const;

function day(iso: string): string {
  return formatDate(iso.slice(0, 10));
}

function CopyAddress({ address }: { address: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  return (
    <Stack gap={6}>
      <span style={{ fontSize: 14, fontWeight: 500 }}>{t("settings.assistants.address")}</span>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
        <code
          dir="ltr"
          style={{
            flex: "1 1 240px",
            minWidth: 0,
            overflowWrap: "anywhere",
            padding: "10px 12px",
            borderRadius: 12,
            background: token("soft"),
            fontSize: 14,
            textAlign: "left",
          }}
        >
          {address}
        </code>
        <ActionButton
          onClick={() => {
            navigator.clipboard.writeText(address).then(
              () => {
                setCopied(true);
              },
              () => undefined,
            );
          }}
        >
          {copied ? t("settings.assistants.copied") : t("settings.assistants.copy")}
        </ActionButton>
      </Box>
    </Stack>
  );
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
  const manager = portfolios.find((p) => p.id === connection.portfolio_id)?.role === "manage";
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

/** Only where this tik takes assistants (the server gives the address to add). */
export function AssistantsSection() {
  const { t } = useTranslation();
  const address = useMe().data?.connector_address ?? null;
  const connections = useConnections(address !== null);
  if (address === null) return null;
  let body;
  if (connections.isPending) body = <CardSkeleton lines={3} />;
  else if (connections.isError) body = <ErrorState retry={() => void connections.refetch()} />;
  else if (connections.data.length === 0)
    body = <Text c={token("muted")}>{t("settings.assistants.empty")}</Text>;
  else
    body = (
      <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {connections.data.map((c) => (
          <ConnectionRow key={c.id} connection={c} />
        ))}
      </ul>
    );
  return (
    <Card fb="assistants-settings" aria-labelledby="settings-assistants">
      <Stack gap={4}>
        <CardTitle id="settings-assistants">{t("settings.assistants.title")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("settings.assistants.note")}
        </Text>
      </Stack>
      <CopyAddress address={address} />
      {body}
      <Text fz={14} c={token("muted")}>
        {t("settings.assistants.stays")}
      </Text>
      <AssistantChanges />
    </Card>
  );
}
