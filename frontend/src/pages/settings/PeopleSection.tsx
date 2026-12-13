import { Box, Stack, Text, TextInput } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useProviderWording } from "../../auth/provider";
import { EMAIL } from "../../lib/email";
import {
  type AccessRequest,
  type Person,
  usePeople,
  usePeopleChanges,
} from "../../people/peopleApi";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../common";
import { ActionButton, errorCode, Note } from "../dataPage/ui";

// People (User interface: Settings): who may sign in to this tik, and the invited people waiting
// for approval. Shown to an admin of a hosted tik only. The operator's own emails are listed but
// can't be removed here.

type Changes = ReturnType<typeof usePeopleChanges>;

const LIST = { listStyle: "none", margin: 0, padding: 0 } as const;
const ROW = {
  borderTop: `1px solid ${token("soft")}`,
  padding: "14px 0",
  display: "flex",
  flexDirection: "column",
  gap: 10,
} as const;
const LINE = { display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center" } as const;

function Failure({ error }: { error: unknown }) {
  const { t } = useTranslation();
  if (error === null) return null;
  const code = errorCode(error);
  return (
    <Note tone="loss" role="alert">
      {t(`settings.people.errors.${code}`, {
        defaultValue: t(`data.errors.${code}`, { defaultValue: t("data.errors.unknown") }),
      })}
    </Note>
  );
}

function Who({ title, children }: { title: ReactNode; children: ReactNode }) {
  return (
    <Stack gap={2} style={{ flex: "1 1 200px", minWidth: 0, overflowWrap: "anywhere" }}>
      <span style={{ fontWeight: 600 }}>{title}</span>
      <span style={{ fontSize: 13, color: token("muted") }}>{children}</span>
    </Stack>
  );
}

function RequestRow({ request, changes }: { request: AccessRequest; changes: Changes }) {
  const { t } = useTranslation();
  const { approve, refuse } = changes;
  const { email, asked_by: askedBy } = request;
  const busy = approve.isPending || refuse.isPending;
  return (
    <li data-fb="access-request-row" style={ROW}>
      <Box style={LINE}>
        <Who title={<bdi dir="ltr">{email}</bdi>}>
          {askedBy.length > 0 && <>{t("settings.people.askedBy")} </>}
          {askedBy.map((by, i) => (
            <span key={by.email}>
              {i > 0 && ", "}
              {by.name !== by.email && (
                <>
                  <bdi>{by.name}</bdi> ·{" "}
                </>
              )}
              <bdi dir="ltr">{by.email}</bdi>
            </span>
          ))}
        </Who>
        <Box style={{ display: "flex", gap: 8 }}>
          <ActionButton
            primary
            aria-label={t("settings.people.approveLabel", { email })}
            disabled={busy}
            loading={approve.isPending && approve.variables === email}
            onClick={() => {
              refuse.reset();
              approve.mutate(email);
            }}
          >
            {t("settings.people.approve")}
          </ActionButton>
          <ActionButton
            aria-label={t("settings.people.refuseLabel", { email })}
            disabled={busy}
            loading={refuse.isPending && refuse.variables === email}
            onClick={() => {
              approve.reset();
              refuse.mutate(email);
            }}
          >
            {t("settings.people.refuse")}
          </ActionButton>
        </Box>
      </Box>
    </li>
  );
}

function PersonRow({ person, remove }: { person: Person; remove: Changes["remove"] }) {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  const { id, email, name } = person;
  return (
    <li data-fb="person-row" style={ROW}>
      <Box style={LINE}>
        <Who title={name !== null ? <bdi>{name}</bdi> : <bdi dir="ltr">{email}</bdi>}>
          {name !== null && (
            <>
              <bdi dir="ltr">{email}</bdi> ·{" "}
            </>
          )}
          {t(`settings.people.allowedBy.${person.allowed_by}`)}
          {!person.signed_in && <> · {t("settings.people.notSignedIn")}</>}
        </Who>
        {id !== null && !confirming && (
          <ActionButton
            aria-label={t("settings.people.removeLabel", { email })}
            disabled={remove.isPending}
            onClick={() => {
              remove.reset();
              setConfirming(true);
            }}
          >
            {t("settings.people.remove")}
          </ActionButton>
        )}
      </Box>
      {id !== null && confirming && (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span style={{ overflowWrap: "anywhere" }}>
              {t("settings.people.confirm", { email })}
            </span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                loading={remove.isPending}
                onClick={() => {
                  remove.mutate(id, {
                    onSettled: () => {
                      setConfirming(false);
                    },
                  });
                }}
              >
                {t("settings.people.confirmYes")}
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
    </li>
  );
}

function AddPerson({ add }: { add: Changes["add"] }) {
  const { t } = useTranslation();
  const provider = useProviderWording();
  const [email, setEmail] = useState("");
  const [invalid, setInvalid] = useState(false);
  return (
    <Stack gap={8}>
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          const next = email.trim();
          add.reset();
          setInvalid(!EMAIL.test(next));
          if (!EMAIL.test(next)) return;
          add.mutate(next, {
            onSuccess: () => {
              setEmail("");
            },
          });
        }}
        style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "flex-end" }}
      >
        <TextInput
          type="email"
          label={t("settings.people.email")}
          dir="ltr"
          value={email}
          onChange={(e) => {
            setEmail(e.currentTarget.value);
          }}
          style={{ flex: "1 1 240px" }}
        />
        <ActionButton primary type="submit" loading={add.isPending}>
          {t("settings.people.add")}
        </ActionButton>
      </form>
      <Text fz={13} c={token("muted")}>
        {t("settings.people.addNote", provider)}
      </Text>
      {invalid && (
        <Note tone="loss" role="alert">
          {t("settings.people.errors.invalid_email")}
        </Note>
      )}
      <Failure error={add.error} />
    </Stack>
  );
}

export function PeopleSection() {
  const { t } = useTranslation();
  const people = usePeople();
  // Held here, not in a row: the row of a settled request goes away, its message stays.
  const changes = usePeopleChanges();
  const requests = people.data?.requests ?? [];
  let list: ReactNode;
  if (people.isPending) list = <CardSkeleton lines={3} />;
  else if (people.isError) list = <ErrorState retry={() => void people.refetch()} />;
  else
    list = (
      <Stack gap={8}>
        <Text component="h3" fz={15} fw={600}>
          {t("settings.people.listTitle")}
        </Text>
        <ul style={LIST}>
          {people.data.people.map((p) => (
            <PersonRow key={p.email} person={p} remove={changes.remove} />
          ))}
        </ul>
      </Stack>
    );
  return (
    <Card fb="people-settings" aria-labelledby="settings-people">
      <Stack gap={4}>
        <CardTitle id="settings-people">{t("settings.people.title")}</CardTitle>
        <Text fz={14} c={token("muted")}>
          {t("settings.people.note")}
        </Text>
      </Stack>
      {requests.length > 0 && (
        <Stack gap={8}>
          <Text component="h3" fz={15} fw={600}>
            {t("settings.people.requestsTitle")}
          </Text>
          <Text fz={13} c={token("muted")}>
            {t("settings.people.requestNote")}
          </Text>
          <ul style={LIST}>
            {requests.map((r) => (
              <RequestRow key={r.email} request={r} changes={changes} />
            ))}
          </ul>
        </Stack>
      )}
      <Failure error={changes.approve.error ?? changes.refuse.error} />
      {list}
      <Failure error={changes.remove.error} />
      <AddPerson add={changes.add} />
    </Card>
  );
}
