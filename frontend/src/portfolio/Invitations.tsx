import { Box, Stack, Text } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { api, unwrap, unwrapEmpty } from "../api/client";
import { PORTFOLIOS_KEY } from "../api/keys";
import type { components } from "../api/schema";
import { useMe } from "../auth/useMe";
import { Card, CardTitle } from "../pages/common";
import { ActionButton, errorCode, Note } from "../pages/dataPage/ui";
import { useRereadOnNotification } from "../push/opened";
import { token } from "../theme/theme";
import { usePortfolio } from "./PortfolioProvider";

// Invitations to a portfolio, addressed to the signed-in user (hosted only): shown above every
// page until answered, so someone with no portfolio yet sees them first. Only accepting gives
// access.

type Invitation = components["schemas"]["MyInvitationOut"];

const INVITATIONS_KEY = ["me", "invitations"] as const;

export function useMyInvitations() {
  const hosted = useMe().data?.is_local === false;
  return useQuery({
    queryKey: INVITATIONS_KEY,
    enabled: hosted,
    // Someone told "I invited you" comes back to a tab that was already open.
    refetchOnWindowFocus: true,
    queryFn: async () => unwrap(await api.GET("/api/me/invitations")),
  });
}

function useAnswer() {
  const client = useQueryClient();
  const { choose } = usePortfolio();
  const refetch = () => client.invalidateQueries({ queryKey: INVITATIONS_KEY });
  // It may have been accepted in another tab: the portfolio is there then.
  const refused = () => client.invalidateQueries({ queryKey: PORTFOLIOS_KEY });
  const path = (id: number) => ({ params: { path: { invitation_id: id } } });
  const accept = useMutation({
    mutationFn: async (id: number) =>
      unwrap(await api.POST("/api/me/invitations/{invitation_id}/accept", path(id))),
    onSuccess: async (portfolio) => {
      // The list must hold the portfolio before it can be switched to.
      await client.invalidateQueries({ queryKey: PORTFOLIOS_KEY });
      choose(portfolio.id);
    },
    onError: refused,
    onSettled: refetch,
  });
  const decline = useMutation({
    mutationFn: async (id: number) => {
      unwrapEmpty(await api.DELETE("/api/me/invitations/{invitation_id}", path(id)));
    },
    onError: refused,
    onSettled: refetch,
  });
  return { accept, decline };
}

function InvitationRow({
  invitation,
  answer,
}: {
  invitation: Invitation;
  answer: ReturnType<typeof useAnswer>;
}) {
  const { t } = useTranslation();
  const { accept, decline } = answer;
  const { id, portfolio_name: name, invited_by_name: byName, invited_by_email: by } = invitation;
  const busy = accept.isPending || decline.isPending;
  return (
    <li
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: 12,
        alignItems: "center",
        borderTop: `1px solid ${token("soft")}`,
        paddingTop: 12,
      }}
    >
      <Stack gap={2} style={{ flex: "1 1 240px", minWidth: 0, overflowWrap: "anywhere" }}>
        <span style={{ fontWeight: 600 }}>
          <bdi>{name}</bdi>
        </span>
        <Text fz={14}>{t(`invitations.roles.${invitation.role}`)}</Text>
        {by !== null && (
          <Text fz={13} c={token("muted")}>
            {t("invitations.by")}{" "}
            {byName !== null && byName !== by && (
              <>
                <bdi>{byName}</bdi> ·{" "}
              </>
            )}
            <bdi dir="ltr">{by}</bdi>
          </Text>
        )}
      </Stack>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        <ActionButton
          primary
          aria-label={t("invitations.acceptLabel", { name })}
          disabled={busy}
          loading={accept.isPending && accept.variables === id}
          onClick={() => {
            decline.reset();
            accept.mutate(id);
          }}
        >
          {t("invitations.accept")}
        </ActionButton>
        <ActionButton
          aria-label={t("invitations.declineLabel", { name })}
          disabled={busy}
          loading={decline.isPending && decline.variables === id}
          onClick={() => {
            accept.reset();
            decline.mutate(id);
          }}
        >
          {t("invitations.decline")}
        </ActionButton>
      </Box>
    </li>
  );
}

export function Invitations() {
  const { t } = useTranslation();
  const invitations = useMyInvitations().data ?? [];
  useRereadOnNotification(INVITATIONS_KEY); // here only: one component is enough to read it once
  // Held here, not in a row: the row of a cancelled invitation goes away, its message stays.
  const answer = useAnswer();
  const error = answer.accept.error ?? answer.decline.error;
  if (invitations.length === 0 && error === null) return null;
  const code = errorCode(error);
  return (
    <Box mb={16}>
      <Card fb="invitations" aria-labelledby="invitations-title">
        <CardTitle id="invitations-title">
          {t(invitations.length > 0 ? "invitations.title" : "invitations.goneTitle")}
        </CardTitle>
        {invitations.length > 0 && (
          <ul
            style={{
              listStyle: "none",
              margin: 0,
              padding: 0,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            {invitations.map((i) => (
              <InvitationRow key={i.id} invitation={i} answer={answer} />
            ))}
          </ul>
        )}
        {error !== null && (
          <Note tone="loss" role="alert">
            {t(`invitations.errors.${code}`, {
              defaultValue: t(`data.errors.${code}`, { defaultValue: t("data.errors.unknown") }),
            })}
          </Note>
        )}
        {invitations.length === 0 && (
          <ActionButton
            style={{ alignSelf: "flex-start" }}
            onClick={() => {
              answer.accept.reset();
              answer.decline.reset();
            }}
          >
            {t("invitations.dismiss")}
          </ActionButton>
        )}
      </Card>
    </Box>
  );
}
