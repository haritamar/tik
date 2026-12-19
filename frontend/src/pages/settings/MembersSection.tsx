import { Box, NativeSelect, Stack, Text, TextInput } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useProviderWording } from "../../auth/provider";
import { useMe } from "../../auth/useMe";
import { EMAIL } from "../../lib/email";
import { formatDate } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import {
  type Member,
  type PendingInvitation,
  type Role,
  useInvitations,
  useIsAdmin,
  useMemberChanges,
  useMembers,
} from "./settingsApi";

// Members (User interface: Settings): who may open this portfolio. Hosted only: locally
// the one user is the owner of everything, so the section isn't there. Any member sees the
// list; a manager invites people by email (they get access once they accept, in the app),
// changes what members may do and removes them.

const ROLES: readonly Role[] = ["manage", "view"];

function useMemberError(error: unknown): string {
  const { t } = useTranslation();
  const code = errorCode(error);
  return t(`settings.members.errors.${code}`, {
    defaultValue: t(`data.errors.${code}`, { defaultValue: t("data.errors.unknown") }),
  });
}

function RoleSelect({
  label,
  value,
  onChange,
  disabled = false,
}: {
  label: string;
  value: Role;
  onChange: (role: Role) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <NativeSelect
      aria-label={label}
      value={value}
      disabled={disabled}
      onChange={(e) => {
        onChange(e.currentTarget.value as Role);
      }}
      data={ROLES.map((r) => ({ value: r, label: t(`settings.members.roles.${r}`) }))}
    />
  );
}

function MemberRow({ member, canManage }: { member: Member; canManage: boolean }) {
  const { t } = useTranslation();
  const { setRole, remove } = useMemberChanges();
  const [confirming, setConfirming] = useState(false);
  // Stepping down from manager asks first, like leaving does.
  const [demoting, setDemoting] = useState(false);
  const busy = setRole.isPending || remove.isPending;
  const error = setRole.error ?? remove.error;
  const errorText = useMemberError(error);
  const who = member.name === member.email ? member.email : member.name;
  return (
    <li
      data-fb="member-row"
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "14px 0",
        display: "flex",
        flexDirection: "column",
        gap: 10,
      }}
    >
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center" }}>
        <Box
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            flex: "1 1 200px",
            minWidth: 0,
          }}
        >
          <span style={{ fontWeight: 600 }}>
            <bdi>{who}</bdi>
            {member.is_me && (
              <span style={{ fontWeight: 400, color: token("muted") }}>
                {" "}
                · {t("settings.members.you")}
              </span>
            )}
          </span>
          <span style={{ fontSize: 13, color: token("muted"), overflowWrap: "anywhere" }}>
            <bdi dir="ltr">{member.email}</bdi>
            {!member.signed_in && <> · {t("settings.members.notSignedIn")}</>}
          </span>
          {member.assistant_details_since != null && (
            <span style={{ fontSize: 13, color: token("muted") }} data-fb="member-assistant">
              {t("settings.members.assistantDetails", {
                date: formatDate(member.assistant_details_since.slice(0, 10)),
              })}
            </span>
          )}
        </Box>
        {canManage ? (
          <>
            <RoleSelect
              label={t("settings.members.roleLabel", { name: who })}
              value={member.role}
              disabled={busy}
              onChange={(role) => {
                if (member.is_me && role !== "manage") setDemoting(true);
                else setRole.mutate({ userId: member.user_id, role });
              }}
            />
            {!confirming && (
              <ActionButton
                aria-label={t("settings.members.removeLabel", { name: who })}
                disabled={busy}
                onClick={() => {
                  setConfirming(true);
                }}
              >
                {t("settings.members.remove")}
              </ActionButton>
            )}
          </>
        ) : (
          <Text fz={14}>{t(`settings.members.roles.${member.role}`)}</Text>
        )}
      </Box>
      {demoting && (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span>{t("settings.members.confirmDemoteSelf")}</span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                loading={setRole.isPending}
                onClick={() => {
                  setRole.mutate(
                    { userId: member.user_id, role: "view" },
                    {
                      onSettled: () => {
                        setDemoting(false);
                      },
                    },
                  );
                }}
              >
                {t("settings.members.confirmDemoteYes")}
              </ActionButton>
              <ActionButton
                onClick={() => {
                  setDemoting(false);
                }}
              >
                {t("settings.cancel")}
              </ActionButton>
            </Box>
          </Stack>
        </Note>
      )}
      {confirming && (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span>
              {member.is_me
                ? t("settings.members.confirmSelf")
                : t("settings.members.confirm", { name: who })}
            </span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                loading={remove.isPending}
                onClick={() => {
                  remove.mutate(
                    { userId: member.user_id, self: member.is_me },
                    {
                      onSettled: () => {
                        setConfirming(false);
                      },
                    },
                  );
                }}
              >
                {t("settings.members.confirmYes")}
              </ActionButton>
              <ActionButton
                onClick={() => {
                  setConfirming(false);
                }}
              >
                {t("settings.cancel")}
              </ActionButton>
            </Box>
          </Stack>
        </Note>
      )}
      {error !== null && (
        <Note tone="loss" role="alert">
          {errorText}
        </Note>
      )}
    </li>
  );
}

/** Someone invited who hasn't answered: their email and role, never whether tik knows them. */
function InvitationRow({
  invitation,
  canManage,
  cancel,
}: {
  invitation: PendingInvitation;
  canManage: boolean;
  cancel: ReturnType<typeof useMemberChanges>["cancelInvitation"];
}) {
  const { t } = useTranslation();
  const { id, email, role } = invitation;
  return (
    <li
      data-fb="invitation-row"
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "14px 0",
        display: "flex",
        flexWrap: "wrap",
        gap: 10,
        alignItems: "center",
      }}
    >
      <Stack gap={2} style={{ flex: "1 1 200px", minWidth: 0, overflowWrap: "anywhere" }}>
        <span style={{ fontWeight: 600 }}>
          <bdi dir="ltr">{email}</bdi>
        </span>
        <span style={{ fontSize: 13, color: token("muted") }}>{t("settings.members.invited")}</span>
      </Stack>
      <Text fz={14}>{t(`settings.members.roles.${role}`)}</Text>
      {canManage && (
        <ActionButton
          aria-label={t("settings.members.cancelInvitationLabel", { email })}
          disabled={cancel.isPending}
          loading={cancel.isPending && cancel.variables === id}
          onClick={() => {
            cancel.mutate(id);
          }}
        >
          {t("settings.members.cancelInvitation")}
        </ActionButton>
      )}
    </li>
  );
}

function PendingInvitations({ canManage }: { canManage: boolean }) {
  const invitations = useInvitations(true);
  // Held here, not in a row: a refused cancel's row may go away, its message stays.
  const { cancelInvitation } = useMemberChanges();
  const errorText = useMemberError(cancelInvitation.error);
  if (invitations.isError) return <ErrorState retry={() => void invitations.refetch()} />;
  const pending = invitations.data ?? [];
  return (
    <>
      {pending.length > 0 && (
        <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {pending.map((i) => (
            <InvitationRow
              key={i.id}
              invitation={i}
              canManage={canManage}
              cancel={cancelInvitation}
            />
          ))}
        </ul>
      )}
      {cancelInvitation.isError && (
        <Note tone="loss" role="alert">
          {errorText}
        </Note>
      )}
    </>
  );
}

function InviteMember() {
  const { t } = useTranslation();
  const provider = useProviderWording();
  const { invite } = useMemberChanges();
  const admin = useIsAdmin();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<Role>("view");
  const [invalid, setInvalid] = useState(false);
  const errorText = useMemberError(invite.error);
  return (
    <Stack gap={8}>
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          const next = email.trim();
          if (!EMAIL.test(next)) {
            setInvalid(true);
            return;
          }
          setInvalid(false);
          invite.mutate(
            { email: next, role },
            {
              onSuccess: () => {
                setEmail("");
              },
            },
          );
        }}
        style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "flex-end" }}
      >
        <TextInput
          type="email"
          label={t("settings.members.email")}
          dir="ltr"
          value={email}
          onChange={(e) => {
            setEmail(e.currentTarget.value);
          }}
          style={{ flex: "1 1 240px" }}
        />
        <NativeSelect
          label={t("settings.members.newRole")}
          value={role}
          onChange={(e) => {
            setRole(e.currentTarget.value as Role);
          }}
          data={ROLES.map((r) => ({ value: r, label: t(`settings.members.roles.${r}`) }))}
        />
        <ActionButton primary type="submit" loading={invite.isPending}>
          {t("settings.members.inviteButton")}
        </ActionButton>
      </form>
      <Text fz={13} c={token("muted")}>
        {t(admin ? "settings.members.inviteNoteAdmin" : "settings.members.inviteNote", provider)}
      </Text>
      {invalid && (
        <Note tone="loss" role="alert">
          {t("settings.members.errors.invalid_email")}
        </Note>
      )}
      {invite.isError && (
        <Note tone="loss" role="alert">
          {errorText}
        </Note>
      )}
    </Stack>
  );
}

/**
 * Shown on a hosted tik only (the one local user owns everything, so it has no members), and not for
 * the demo, which everyone may view and which has none.
 */
export function MembersSection() {
  const { t } = useTranslation();
  const me = useMe();
  const { current } = usePortfolio();
  const hosted = me.data?.is_local === false && current?.is_demo !== true;
  const { canManage } = usePortfolioScope();
  const members = useMembers(hosted);
  if (!hosted || !current) return null;
  let body: ReactNode;
  if (members.isPending) body = <CardSkeleton lines={3} />;
  else if (members.isError) body = <ErrorState retry={() => void members.refetch()} />;
  else if (members.data.length === 0)
    body = <Text c={token("muted")}>{t("settings.members.empty")}</Text>;
  else
    body = (
      <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {members.data.map((m) => (
          <MemberRow key={m.user_id} member={m} canManage={canManage} />
        ))}
      </ul>
    );
  return (
    <Card fb="members-settings" aria-labelledby="settings-members">
      <Stack gap={4}>
        <CardTitle id="settings-members">{t("settings.members.title")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("settings.members.note")}
        </Text>
      </Stack>
      {!canManage && <Note tone="soft">{t("settings.members.viewerNote")}</Note>}
      {body}
      <PendingInvitations canManage={canManage} />
      {canManage && <InviteMember />}
    </Card>
  );
}
