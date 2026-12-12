import { Box, Stack } from "@mantine/core";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { signOutEverywhere } from "../../auth/signOut";
import { token } from "../../theme/theme";
import { Card, CardTitle } from "../common";
import { ActionButton, errorCode, Note } from "../dataPage/ui";

// Sign out on all devices (User interface: Settings): for a lost phone. Hosted only; it asks
// first, in the page, since it signs out this browser too.

export function SignOutSection() {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  const end = useMutation({ mutationFn: signOutEverywhere });
  return (
    <Card fb="sign-out-everywhere" aria-labelledby="settings-sign-out">
      <Stack gap={12}>
        <CardTitle id="settings-sign-out">{t("settings.signOutAll.title")}</CardTitle>
        <span style={{ fontSize: 14, color: token("muted") }}>{t("settings.signOutAll.note")}</span>
        {confirming ? (
          <Note tone="soft" role="alert">
            <Stack gap={10}>
              <span>{t("settings.signOutAll.confirm")}</span>
              <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                <ActionButton
                  primary
                  loading={end.isPending}
                  onClick={() => {
                    end.mutate(undefined, {
                      onError: () => {
                        setConfirming(false);
                      },
                    });
                  }}
                >
                  {t("settings.signOutAll.confirmYes")}
                </ActionButton>
                <ActionButton
                  disabled={end.isPending}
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
              onClick={() => {
                end.reset();
                setConfirming(true);
              }}
            >
              {t("settings.signOutAll.action")}
            </ActionButton>
          </Box>
        )}
        {end.isError && (
          <Note tone="loss" role="alert">
            {t(`data.errors.${errorCode(end.error)}`, {
              defaultValue: t("data.errors.unknown"),
            })}
          </Note>
        )}
      </Stack>
    </Card>
  );
}
