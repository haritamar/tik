import { Stack, Switch, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { Card, CardTitle } from "../pages/common";
import { errorCode, Note } from "../pages/dataPage/ui";
import { token } from "../theme/theme";
import { deviceState, type Kind, NotAllowed, type ReadyDevice, setKind } from "./device";

// Notifications on this device (User interface: Settings), in a hosted tik: a switch for each thing
// this user may be told of (the server says which).

const DEVICE_KEY = ["notifications", "device"] as const;

export function NotificationsSection() {
  const { t } = useTranslation();
  const client = useQueryClient();
  // Read again on return: the permission may have been changed in the browser's settings.
  const device = useQuery({
    queryKey: DEVICE_KEY,
    queryFn: deviceState,
    refetchOnWindowFocus: "always",
  }).data;
  const change = useMutation({
    mutationFn: (c: { device: ReadyDevice; kind: Kind; on: boolean }) =>
      setKind(c.device, c.kind, c.on),
    onSettled: () => client.invalidateQueries({ queryKey: DEVICE_KEY }),
  });
  // Nothing to offer, or not known: the pages in the app say it in any case.
  if (device === undefined || device.state === "none") return null;
  const refused = change.error instanceof NotAllowed;
  return (
    <Card fb="notification-settings" aria-labelledby="settings-notifications">
      <Stack gap={4}>
        <CardTitle id="settings-notifications">{t("notifications.title")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("notifications.note")}
        </Text>
      </Stack>
      {device.state === "ready" ? (
        <Stack gap={14}>
          {device.kinds.map((kind) => (
            <Switch
              key={kind}
              label={t(`notifications.kinds.${kind}.label`)}
              // Its name alone: the description would otherwise be read as part of it.
              aria-label={t(`notifications.kinds.${kind}.label`)}
              description={t(`notifications.kinds.${kind}.about`)}
              checked={device.on.includes(kind)}
              disabled={change.isPending}
              onChange={(event) => {
                change.mutate({ device, kind, on: event.currentTarget.checked });
              }}
            />
          ))}
        </Stack>
      ) : (
        <Note tone="soft">{t(`notifications.${device.state}`)}</Note>
      )}
      {change.isError && device.state !== "blocked" && (
        <Note tone="loss" role="alert">
          {refused
            ? t("notifications.notAllowed")
            : t(`notifications.errors.${errorCode(change.error)}`, {
                defaultValue: t("notifications.failed"),
              })}
        </Note>
      )}
    </Card>
  );
}
